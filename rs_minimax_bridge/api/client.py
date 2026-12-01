import re
import frappe
import requests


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

    def _get_user_password(self) -> str:
        for field in ("user_password", "password"):
            try:
                val = self.settings.get_password(field, raise_exception=False)
                if val:
                    return val
            except Exception:
                pass
        frappe.throw("Не указан User Password в Minimax Settings.")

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
    ):
        url = f"{self.base_url}/api/orgs/{self.org_id}/{endpoint.lstrip('/')}"

        for attempt in range(2):
            token = self.get_access_token(force_refresh=(attempt == 1))
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
            resp = requests.request(method, url, headers=headers, params=params, json=json_data, timeout=30)
            if resp.status_code == 401 and attempt == 0:
                continue
            break

        if resp.status_code == 404 and allow_not_found:
            return None, resp.headers

        if resp.status_code >= 400:
            frappe.log_error(
                f"{method} {url}\nParams: {params}\nPayload: {json_data}\nResponse: {resp.text}",
                "Minimax API Error",
            )
            frappe.throw(f"Ошибка Minimax API [{resp.status_code}] на {endpoint}: {resp.text}")

        data = {} if (resp.status_code == 204 or not resp.text) else resp.json()
        return data, resp.headers

    def request(
        self,
        method: str,
        endpoint: str,
        params: dict = None,
        json_data: dict = None,
        allow_not_found: bool = False,
    ):
        data, _ = self._raw_request(
            method,
            endpoint,
            params=params,
            json_data=json_data,
            allow_not_found=allow_not_found,
        )
        return data

    def request_cached(self, endpoint: str, params: dict = None, ttl: int = 3600):
        param_key = "&".join(f"{k}={v}" for k, v in sorted((params or {}).items()))
        cache_key = f"minimax_rs:ref:{self.org_id}:{endpoint}:{param_key}"
        cached = frappe.cache.get_value(cache_key)
        if cached is not None:
            return cached

        data = self.request("GET", endpoint, params=params)
        frappe.cache.set_value(cache_key, data, expires_in_sec=ttl)
        return data

    def create_and_get_id(self, endpoint: str, json_data: dict, id_field: str = None) -> int:
        data, headers = self._raw_request("POST", endpoint, json_data=json_data)
        if isinstance(data, dict) and id_field and data.get(id_field):
            return int(data[id_field])

        location = headers.get("Location") or headers.get("location") or ""
        match = re.search(r"/(\d+)/?(?:\?.*)?$", location.strip())
        if match:
            return int(match.group(1))

        frappe.throw(
            f"Minimax принял POST на {endpoint}, но не вернул ID ни в теле ответа, ни в заголовке Location."
        )
