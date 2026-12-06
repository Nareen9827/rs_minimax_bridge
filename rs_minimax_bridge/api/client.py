import json
import re
import time
from datetime import datetime
from urllib.parse import urljoin

import frappe
import requests
from frappe.utils import cint, nowdate

RATE_LIMIT_DELAY = 0.35
DAILY_QUOTA_LIMIT = 1000
DAILY_QUOTA_WARN_AT = 850
SECRET_KEYS = {"password", "user_password", "client_secret", "token", "access_token", "authorization"}


def mask_secrets(obj):
	"""Rekurzivno maskira osetljive kljuceve pre upisa u Minimax Sync Log."""
	if isinstance(obj, dict):
		return {
			k: ("***" if str(k).lower() in SECRET_KEYS else mask_secrets(v))
			for k, v in obj.items()
		}
	if isinstance(obj, list):
		return [mask_secrets(v) for v in obj]
	return obj


def _quota_cache_key(scope_id: str) -> str:
	day = datetime.utcnow().strftime("%Y%m%d")
	safe_scope = re.sub(r"[^A-Za-z0-9_-]", "_", str(scope_id or "default"))
	return f"minimax_calls_{day}_{safe_scope}"


@frappe.whitelist()
def get_api_quota_status():
	"""Vraca trenutno stanje dnevne API kvote za prikaz u Minimax Settings."""
	frappe.has_permission("Minimax Settings", "read", throw=True)
	settings = frappe.get_single("Minimax Settings")
	scope = settings.company or settings.organisation_id or "default"
	key = _quota_cache_key(scope)
	used = cint(frappe.cache.get(frappe.cache.make_key(key)) or 0)
	return {
		"used": used,
		"limit": DAILY_QUOTA_LIMIT,
		"warn_at": DAILY_QUOTA_WARN_AT,
		"percent": round((used / DAILY_QUOTA_LIMIT) * 100, 1) if DAILY_QUOTA_LIMIT else 0,
	}


@frappe.whitelist()
def reset_test_ids(confirm: int = 0):
	"""Cisti testne minimax_*_id i red cekanja pri cistom prelazu Test -> Production."""
	frappe.only_for("System Manager")
	if not cint(confirm):
		frappe.throw("Prosledite confirm=1 da potvrdite brisanje testnih Minimax ID polja.")

	targets = [
		("Customer", "custom_minimax_customer_id"),
		("Supplier", "custom_minimax_supplier_id"),
		("Item", "custom_minimax_item_id"),
		("Sales Invoice", "custom_minimax_doc_number"),
		("Sales Invoice", "custom_minimax_payment_status"),
		("Purchase Invoice", "custom_minimax_received_id"),
		("Payment Entry", "custom_minimax_advance_id"),
	]
	cleared = {}
	for dt, field in targets:
		if frappe.db.has_column(dt, field):
			frappe.db.sql(f"UPDATE `tab{dt}` SET `{field}` = NULL WHERE `{field}` IS NOT NULL")
			cleared[f"{dt}.{field}"] = True

	frappe.db.delete("Minimax Sync Queue")
	frappe.db.set_single_value("Minimax Settings", "last_issued_poll_at", None)
	frappe.db.set_single_value("Minimax Settings", "last_received_poll_at", None)
	frappe.db.commit()
	return {"status": "ok", "cleared": cleared}


class MinimaxClient:
	def __init__(self):
		self.settings = frappe.get_single("Minimax Settings")
		if not self.settings.enabled:
			frappe.throw("Integracija Minimax RS je iskljucena u Minimax Settings.")

		self.base_url = (self.settings.api_base_url or "https://moj.minimax.rs/RS/API").rstrip("/")
		self.auth_url = (self.settings.auth_url or "https://moj.minimax.rs/RS/AUT/oauth20/token").rstrip("/")
		self.org_id = str(self.settings.organisation_id or "").strip()
		if not self.org_id:
			frappe.throw("Nije unet Organisation ID u Minimax Settings.")
		self.quota_scope = self.settings.company or self.org_id

	def _token_cache_key(self) -> str:
		return f"minimax_rs:oauth_token:{self.org_id}:{self.settings.username}"

	def _get_user_password(self) -> str:
		for field in ("user_password", "password"):
			val = self.settings.get_password(field, raise_exception=False)
			if val:
				return val
		frappe.throw("Nije unet User Password u Minimax Settings.")

	def get_access_token(self, force_refresh: bool = False) -> str:
		cache_key = self._token_cache_key()
		if not force_refresh:
			cached = frappe.cache.get_value(cache_key)
			if cached:
				return cached

		payload = {
			"client_id": self.settings.client_id,
			"client_secret": self.settings.get_password("client_secret"),
			"grant_type": "password",
			"username": self.settings.username,
			"password": self._get_user_password(),
			"scope": "minimax.rs",
		}
		resp = requests.post(self.auth_url, data=payload, timeout=20)
		if resp.status_code != 200:
			self._write_sync_log(
				direction="Outbound",
				status="Error",
				req_payload={"url": self.auth_url, "payload": payload},
				resp_text=resp.text,
				error_msg=f"OAuth2 HTTP {resp.status_code}",
			)
			frappe.throw(f"Greska autorizacije Minimax API ({resp.status_code}): {resp.text[:300]}")

		data = resp.json()
		token = data["access_token"]
		expires_in = cint(data.get("expires_in") or 3600)
		ttl = max(60, expires_in - 120)
		frappe.cache.set_value(cache_key, token, expires_in_sec=ttl)
		return token

	def _throttle(self):
		"""Obezbedjuje pauzu >= 0.35s izmedju poziva (zastita od HTTP 429 / limita 3 req/s)."""
		ts_key = f"minimax_rs:last_call_ts:{self.org_id}"
		now = time.time()
		last_ts = frappe.cache.get_value(ts_key)
		if last_ts:
			elapsed = now - float(last_ts)
			if elapsed < RATE_LIMIT_DELAY:
				time.sleep(RATE_LIMIT_DELAY - elapsed)
		frappe.cache.set_value(ts_key, str(time.time()), expires_in_sec=10)

	def _track_quota(self) -> int:
		rkey = frappe.cache.make_key(_quota_cache_key(self.quota_scope))
		count = frappe.cache.incrby(rkey, 1)
		if count == 1:
			frappe.cache.expire(rkey, 86400)
		if count == DAILY_QUOTA_WARN_AT:
			frappe.log_error(
				f"Dostignuto {count}/{DAILY_QUOTA_LIMIT} dnevnih Minimax API poziva za {self.quota_scope}.",
				"Minimax API Quota Warning",
			)
		return cint(count)

	def _write_sync_log(
		self,
		direction: str,
		status: str,
		req_payload=None,
		resp_text: str = "",
		error_msg: str = "",
		ref_doctype: str = "Minimax Settings",
		ref_name: str = "Minimax Settings",
	):
		"""Upisuje audit zapis u Minimax Sync Log sa maskiranjem tajni i eksplicitnim commit-om."""
		try:
			safe_req = mask_secrets(req_payload) if req_payload is not None else None
			log = frappe.get_doc(
				{
					"doctype": "Minimax Sync Log",
					"reference_doctype": ref_doctype,
					"reference_name": ref_name,
					"direction": direction,
					"status": status,
					"request_payload": json.dumps(safe_req, ensure_ascii=False, indent=2)[:15000] if safe_req else "",
					"response_payload": (resp_text or "")[:15000],
					"error_message": (error_msg or "")[:5000],
				}
			)
			log.insert(ignore_permissions=True)
			if status == "Error":
				frappe.db.commit()
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Minimax Sync Log Write Failure")

	def _build_url(self, endpoint: str) -> str:
		ep = (endpoint or "").lstrip("/")
		if ep.startswith("http://") or ep.startswith("https://"):
			return ep
		if ep.startswith("api/"):
			return f"{self.base_url}/{ep}"
		return f"{self.base_url}/api/orgs/{self.org_id}/{ep}"

	def _raw_request(
		self,
		method: str,
		endpoint: str,
		params: dict = None,
		json_data: dict = None,
		allow_not_found: bool = False,
		log_sync: bool = None,
		ref_doctype: str = "Minimax Settings",
		ref_name: str = "Minimax Settings",
		expect_binary: bool = False,
		timeout: int = 25,
	):
		method = method.upper()
		url = self._build_url(endpoint)
		should_log = (method in ("POST", "PUT", "DELETE")) if log_sync is None else bool(log_sync)
		direction = "Inbound" if method == "GET" else "Outbound"

		resp = None
		for attempt in range(2):
			token = self.get_access_token(force_refresh=(attempt == 1))
			headers = {
				"Authorization": f"Bearer {token}",
				"Accept": "application/pdf" if expect_binary else "application/json",
			}
			if json_data is not None:
				headers["Content-Type"] = "application/json"

			self._throttle()
			self._track_quota()
			resp = requests.request(
				method=method,
				url=url,
				params=params,
				json=json_data,
				headers=headers,
				timeout=timeout,
			)
			if resp.status_code == 401 and attempt == 0:
				continue
			break

		if allow_not_found and resp.status_code == 404:
			return None, dict(resp.headers)

		if resp.status_code >= 400:
			raw_err = resp.text or f"HTTP {resp.status_code}"
			self._write_sync_log(
				direction=direction,
				status="Error",
				req_payload={"method": method, "url": url, "params": params, "body": json_data},
				resp_text=raw_err,
				error_msg=f"HTTP {resp.status_code} {method} {endpoint}",
				ref_doctype=ref_doctype,
				ref_name=ref_name,
			)
			if resp.status_code == 409 and ("RowVersion" in raw_err or "Concurrency" in raw_err):
				frappe.throw(
					"Konflikt verzije (RowVersion): dokument je u medjuvremenu izmenjen u Minimax RS. "
					"Osvezite status iz Minimax-a pa pokusajte ponovo.",
					title="Minimax Concurrency Error",
				)
			frappe.throw(
				f"Minimax API greska ({resp.status_code}) na {method} {endpoint}: {raw_err[:600]}",
				title="Minimax API Error",
			)

		if should_log:
			resp_preview = f"<binary {len(resp.content)} bytes>" if expect_binary else resp.text
			self._write_sync_log(
				direction=direction,
				status="Success",
				req_payload={"method": method, "url": url, "params": params, "body": json_data},
				resp_text=resp_preview,
				ref_doctype=ref_doctype,
				ref_name=ref_name,
			)

		if expect_binary:
			return resp.content, dict(resp.headers)

		if not resp.text or not resp.text.strip():
			return {}, dict(resp.headers)

		try:
			return resp.json(), dict(resp.headers)
		except ValueError:
			return {"raw": resp.text}, dict(resp.headers)

	def request(self, method: str, endpoint: str, **kwargs):
		data, _headers = self._raw_request(method, endpoint, **kwargs)
		return data

	def request_cached(self, endpoint: str, params: dict = None, ttl: int = 3600):
		key_suffix = json.dumps(params or {}, sort_keys=True)
		cache_key = f"minimax_rs:cache:{self.org_id}:{endpoint}:{key_suffix}"
		cached = frappe.cache.get_value(cache_key)
		if cached is not None:
			return cached
		data = self.request("GET", endpoint, params=params, log_sync=False)
		frappe.cache.set_value(cache_key, data, expires_in_sec=ttl)
		return data

	def create_and_get_id(
		self,
		endpoint: str,
		json_data: dict,
		id_field: str = None,
		ref_doctype: str = "Minimax Settings",
		ref_name: str = "Minimax Settings",
	) -> int:
		"""POST sa izvlacenjem ID-a iz tela odgovora ili zaglavlja Headers.Location (201 Created)."""
		data, headers = self._raw_request(
			"POST",
			endpoint,
			json_data=json_data,
			ref_doctype=ref_doctype,
			ref_name=ref_name,
		)
		if isinstance(data, dict):
			if id_field and data.get(id_field):
				return int(data[id_field])
			for candidate in ("IssuedInvoiceId", "CustomerId", "ItemId", "CreatedEntityId", "ID"):
				if data.get(candidate):
					return int(data[candidate])

		location = headers.get("Location") or headers.get("location") or ""
		match = re.search(r"/(\d+)(?:\?.*)?$", location.strip())
		if match:
			return int(match.group(1))

		frappe.throw(f"Minimax nije vratio ID novokreiranog zapisa za POST {endpoint} (Location: {location!r}).")

	def custom_action(
		self,
		endpoint: str,
		action_name: str,
		row_version: str = None,
		ref_doctype: str = "Minimax Settings",
		ref_name: str = "Minimax Settings",
	):
		"""Poziva Minimax akciju na dokumentu (npr. issue, issueAndGeneratepdf, generatepdf)."""
		params = {}
		if row_version:
			params["rowVersion"] = row_version
		return self.request(
			"PUT",
			f"{endpoint.rstrip('/')}/actions/{action_name}",
			params=params or None,
			ref_doctype=ref_doctype,
			ref_name=ref_name,
		)
