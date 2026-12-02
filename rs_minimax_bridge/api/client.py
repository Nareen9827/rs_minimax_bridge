import json
import re
import time
import frappe
import requests

SENSITIVE_KEYS = {
    "password",
    "user_password",
    "client_secret",
    "token",
    "access_token",
    "authorization",
}
MIN_REQUEST_INTERVAL = 0.35  # Minimax limit: max 3 requests/sec
DAILY_QUOTA_LIMIT = 1000     # Minimax limit: 1000 calls per rolling 24h
DAILY_QUOTA_WARN = 850


class MinimaxClient:
    def __init__(self):
        self.settings = frappe.get_single("Minimax Settings")
        if not self.settings.enabled:
            frappe.throw("Интеграция Minimax RS отключена в Minimax Settings.")

        self.base_url = (self.settings.api_base_url or "https://moj.minimax.rs/RS/API").rstrip("/")
        self.auth_url = (self.settings.auth_url or "https://moj.minimax.rs/RS/AUT/oauth20/token").rstrip("/")
        self.org_id = str(self.settings.organisation_id or "").strip()
        if not self.org_id:
            frappe.throw("Не указан Organisation ID в Minimax Settings.")

    def _token_cache_key(self) -> str:
        return f"minimax_rs:oauth_token:{self.org_id}:{self.settings.username}"

    def _quota_cache_key(self) -> str:
        return f"minimax_rs:daily_calls:{self.org_id}:{time.strftime('%Y%m%d')}"

    def _get_user_password(self) -> str:
        for field in ("user_password", "password"):
            try:
                val = self.settings.get_password(field, raise_exception=False)
                if val:
                    return val
            except Exception:
                pass
        frappe.throw("Не указан User Password в Minimax Settings.")

    def _throttle(self):
        time.sleep(MIN_REQUEST_INTERVAL)

    def _track_quota(self) -> int:
        key = self._quota_cache_key()
        current = int(frappe.cache.get_value(key) or 0) + 1
        frappe.cache.set_value(key, current, expires_in_sec=86400)
        if current == DAILY_QUOTA_WARN:
            frappe.log_error(
                f"Использовано {current} из {DAILY_QUOTA_LIMIT} суточных вызовов Minimax API (Org {self.org_id}).",
                "Minimax Quota Warning",
            )
        return current

    def get_daily_calls_count(self) -> int:
        return int(frappe.cache.get_value(self._quota_cache_key()) or 0)

    def _mask_sensitive(self, data):
        if isinstance(data, dict):
            return {
                k: ("***" if str(k).lower() in SENSITIVE_KEYS else self._mask_sensitive(v))
                for k, v in data.items()
            }
        if isinstance(data, list):
            return [self._mask_sensitive(item) for item in data]
        return data

    def _write_sync_log(
        self,
        method: str,
        endpoint: str,
        status_code: int,
        json_data=None,
        response_text: str = "",
        error_message: str = "",
        reference_doctype: str = None,
        reference_name: str = None,
    ):
        try:
            ref_dt = reference_doctype or "Minimax Settings"
            ref_dn = reference_name or ("Minimax Settings" if ref_dt == "Minimax Settings" else "")
            if not ref_dn or not frappe.db.exists(ref_dt, ref_dn):
                ref_dt = "Minimax Settings"
                ref_dn = "Minimax Settings"

            masked = self._mask_sensitive(json_data) if json_data is not None else None
            req_preview = f"// {method.upper()} {endpoint}\n"
            if masked is not None:
                req_preview += json.dumps(masked, indent=2, ensure_ascii=False)

            log = frappe.new_doc("Minimax Sync Log")
            log.direction = "Outbound" if method.upper() in ("POST", "PUT", "DELETE") else "Inbound"
            log.reference_doctype = ref_dt
            log.reference_name = ref_dn
            log.status = "Success" if status_code < 400 else "Error"
            log.request_payload = req_preview[:10000]
            log.response_payload = (response_text or f"HTTP {status_code}")[:10000]
            if error_message:
                log.error_message = error_message[:5000]
            log.insert(ignore_permissions=True)
            frappe.db.commit()
        except Exception:
            frappe.log_error(frappe.get_traceback(), "Minimax Sync Log Write Error")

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
        self._throttle()
        self._track_quota()
        resp = requests.post(self.auth_url, data=payload, timeout=20)
        if resp.status_code != 200:
            self._write_sync_log(
                "POST",
                "oauth20/token",
                resp.status_code,
                json_data=payload,
                response_text=resp.text,
                error_message=f"OAuth2 token error ({resp.status_code})",
            )
            frappe.log_error(resp.text, "Minimax OAuth2 Token Error")
            frappe.throw(f"Ошибка авторизации Minimax API ({resp.status_code}): {resp.text}")

        data = resp.json()
        new_token = data["access_token"]
        expires_in = int(data.get("expires_in", 3600))
        ttl = max(60, expires_in - 120)

        frappe.cache.set_value(cache_key, new_token, expires_in_sec=ttl)
        return new_token

    def _raw_request(
        self,
        method: str,
        endpoint: str,
        params: dict = None,
        json_data: dict = None,
        allow_not_found: bool = False,
        reference_doctype: str = None,
        reference_name: str = None,
        log_sync: bool = None,
    ):
        method_upper = method.upper()
        clean_ep = endpoint.lstrip("/")
        url = f"{self.base_url}/api/orgs/{self.org_id}/{clean_ep}"

        resp = None
        for attempt in range(2):
            token = self.get_access_token(force_refresh=(attempt == 1))
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
            self._throttle()
            self._track_quota()
            resp = requests.request(
                method_upper,
                url,
                headers=headers,
                params=params,
                json=json_data,
                timeout=30,
            )
            if resp.status_code == 401 and attempt == 0:
                continue
            break

        should_log = (
            log_sync
            if log_sync is not None
            else (method_upper in ("POST", "PUT", "DELETE") or resp.status_code >= 400)
        )

        if resp.status_code == 404 and allow_not_found:
            if log_sync:
                self._write_sync_log(
                    method_upper,
                    clean_ep,
                    resp.status_code,
                    json_data=json_data,
                    response_text=resp.text,
                    reference_doctype=reference_doctype,
                    reference_name=reference_name,
                )
            return None, resp.headers

        if resp.status_code >= 400:
            err_msg = f"HTTP {resp.status_code} на {clean_ep}: {resp.text}"
            if "RowVersion" in (resp.text or "") or "Concurrency" in (resp.text or ""):
                err_msg = (
                    "Конфликт версий (RowVersion): документ был изменён в интерфейсе Minimax. "
                    "Обновите статус документа из Minimax и повторите попытку.\n"
                    f"Детали: {resp.text}"
                )

            self._write_sync_log(
                method_upper,
                clean_ep,
                resp.status_code,
                json_data=json_data,
                response_text=resp.text,
                error_message=err_msg,
                reference_doctype=reference_doctype,
                reference_name=reference_name,
            )
            frappe.log_error(
                f"{method_upper} {url}\nParams: {params}\nPayload: {self._mask_sensitive(json_data)}\nResponse: {resp.text}",
                "Minimax API Error",
            )
            frappe.throw(f"Ошибка Minimax API [{resp.status_code}] на {clean_ep}: {resp.text}")

        if should_log:
            self._write_sync_log(
                method_upper,
                clean_ep,
                resp.status_code,
                json_data=json_data,
                response_text=resp.text,
                reference_doctype=reference_doctype,
                reference_name=reference_name,
            )

        if resp.status_code == 204 or not resp.text:
            data = {}
        else:
            try:
                data = resp.json()
            except ValueError:
                data = {}
        return data, resp.headers

    def request(
        self,
        method: str,
        endpoint: str,
        params: dict = None,
        json_data: dict = None,
        allow_not_found: bool = False,
        reference_doctype: str = None,
        reference_name: str = None,
        log_sync: bool = None,
    ):
        data, _ = self._raw_request(
            method,
            endpoint,
            params=params,
            json_data=json_data,
            allow_not_found=allow_not_found,
            reference_doctype=reference_doctype,
            reference_name=reference_name,
            log_sync=log_sync,
        )
        return data

    def request_cached(self, endpoint: str, params: dict = None, ttl: int = 3600):
        param_key = "&".join(f"{k}={v}" for k, v in sorted((params or {}).items()))
        cache_key = f"minimax_rs:ref:{self.org_id}:{endpoint}:{param_key}"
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
        reference_doctype: str = None,
        reference_name: str = None,
    ) -> int:
        data, headers = self._raw_request(
            "POST",
            endpoint,
            json_data=json_data,
            reference_doctype=reference_doctype,
            reference_name=reference_name,
            log_sync=True,
        )
        if isinstance(data, dict) and id_field and data.get(id_field):
            return int(data[id_field])

        location = headers.get("Location") or headers.get("location") or ""
        match = re.search(r"/(\d+)/?(?:\?.*)?$", location.strip())
        if match:
            return int(match.group(1))

        frappe.throw(
            f"Minimax принял POST на {endpoint}, но не вернул ID ни в теле ответа, ни в заголовке Location."
        )


@frappe.whitelist()
def get_api_quota_status():
    frappe.has_permission("Minimax Settings", "read", throw=True)
    client = MinimaxClient()
    used = client.get_daily_calls_count()
    return {
        "used_today": used,
        "daily_limit": DAILY_QUOTA_LIMIT,
        "remaining": max(0, DAILY_QUOTA_LIMIT - used),
    }
