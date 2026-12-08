#!/usr/bin/env python3
"""Minimax RS API probe — точечные живые проверки на ТЕСТОВОЙ организации.

Сохраняет каждый ответ как есть (статус, заголовки, тело) в tests/fixtures/test_org/,
ведёт журнал запросов (.probe/request_log.jsonl) для учёта квоты.

Только stdlib, совместим с Python 3.9 (запуск на хосте macOS).
См. docs/PROBE_RUNBOOK.md — какие команды и в каком порядке запускать.

Учётные данные — из окружения или файла .env.probe в корне репозитория:
    MINIMAX_CLIENT_ID, MINIMAX_CLIENT_SECRET, MINIMAX_USERNAME, MINIMAX_PASSWORD, MINIMAX_ORG_ID
    (опционально) MINIMAX_BASE_URL, MINIMAX_TOKEN_URL
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PROBE_DIR = REPO_ROOT / ".probe"
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "test_org"
LOG_FILE = PROBE_DIR / "request_log.jsonl"
TOKEN_FILE = PROBE_DIR / "token.json"
ENV_FILE = REPO_ROOT / ".env.probe"

DEFAULT_BASE_URL = "https://moj.minimax.rs/RS/API"
DEFAULT_TOKEN_URL = "https://moj.minimax.rs/RS/AUT/oauth20/token"

# D3: только эти действия над исходящими документами. sendEInvoice и всё, что ведёт в SEF, — запрещено.
ALLOWED_ACTIONS = {"issue", "issueAndGeneratepdf", "generatepdf"}

# Лимит 3 запроса/с — держим запас.
MIN_INTERVAL_SEC = 0.4

DAILY_QUOTA = 1000
MONTHLY_QUOTA = 20000

# Справочники и списки для T2. Пути с пометкой UNVERIFIED выведены из ResourceUrl / документации
# и не подтверждены фикстурами — 404 тоже результат, его сохраняем.
RECON_REQUESTS = [
	# (имя фикстуры, путь, query, org_scoped)
	("t2_currentuser_orgs", "/api/currentuser/orgs", {}, False),  # UNVERIFIED path
	("t2_document_numbering", "document-numbering", {}, True),
	("t2_report_templates", "report-templates", {}, True),
	("t2_warehouses", "warehouses", {}, True),
	("t2_payment_methods", "paymentmethods", {}, True),  # UNVERIFIED path (ResourceUrl: /api/org/{org}/paymentMethod/{id})
	("t2_vatrates", "vatrates", {}, True),
	("t2_vatrates_dated", "vatrates", {"date": "TODAY"}, True),
	("t2_customers", "customers", {"PageSize": "1000"}, True),
	("t2_items", "items", {"PageSize": "1000"}, True),
	("t2_issuedinvoices_list", "issuedinvoices", {"PageSize": "100"}, True),
	("t2_receivedinvoices_list", "receivedinvoices", {"PageSize": "100"}, True),
	# Кандидаты для Otpremnica (G19) и SEF-статусов (G3) — UNVERIFIED, проверяем существование.
	("t2_cand_stockentry", "stockentry", {"PageSize": "10"}, True),
	("t2_cand_outbox", "outbox", {"PageSize": "10"}, True),
]


class ProbeError(Exception):
	pass


# --------------------------------------------------------------------------- config


def load_env_file(path: Path) -> dict:
	values = {}
	if not path.exists():
		return values
	for raw in path.read_text(encoding="utf-8").splitlines():
		line = raw.strip()
		if not line or line.startswith("#") or "=" not in line:
			continue
		key, _, value = line.partition("=")
		values[key.strip()] = value.strip().strip('"').strip("'")
	return values


def load_config(require_credentials: bool = True) -> dict:
	file_values = load_env_file(ENV_FILE)

	def get(name: str, default: str | None = None) -> str | None:
		return os.environ.get(name) or file_values.get(name) or default

	cfg = {
		"client_id": get("MINIMAX_CLIENT_ID"),
		"client_secret": get("MINIMAX_CLIENT_SECRET"),
		"username": get("MINIMAX_USERNAME"),
		"password": get("MINIMAX_PASSWORD"),
		"org_id": get("MINIMAX_ORG_ID"),
		"base_url": (get("MINIMAX_BASE_URL", DEFAULT_BASE_URL) or "").rstrip("/"),
		"token_url": get("MINIMAX_TOKEN_URL", DEFAULT_TOKEN_URL),
	}
	blocked_raw = get("MINIMAX_BLOCKED_ORG_IDS", "") or ""
	blocked_orgs = {item.strip() for item in blocked_raw.split(",") if item.strip()}
	cfg["blocked_orgs"] = blocked_orgs

	if not cfg["org_id"]:
		raise ProbeError("MINIMAX_ORG_ID не задан (.env.probe или окружение).")
	if not str(cfg["org_id"]).strip().isdigit():
		raise ProbeError(
			"MINIMAX_ORG_ID должен быть числовым ID организации, а не %r." % cfg["org_id"]
		)
	if str(cfg["org_id"]).strip() in blocked_orgs:
		raise ProbeError(
			"MINIMAX_ORG_ID = %s заблокирован через MINIMAX_BLOCKED_ORG_IDS." % cfg["org_id"]
		)
	if require_credentials:
		missing = [k for k in ("client_id", "client_secret", "username", "password") if not cfg[k]]
		if missing:
			raise ProbeError("Не заданы учётные данные: %s" % ", ".join(missing))
	return cfg


# --------------------------------------------------------------------------- log / quota


def now_utc() -> datetime:
	return datetime.now(timezone.utc)


def append_log(entry: dict) -> None:
	PROBE_DIR.mkdir(exist_ok=True)
	with LOG_FILE.open("a", encoding="utf-8") as fh:
		fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def read_log() -> list:
	if not LOG_FILE.exists():
		return []
	entries = []
	for line in LOG_FILE.read_text(encoding="utf-8").splitlines():
		if line.strip():
			entries.append(json.loads(line))
	return entries


def quota_summary() -> dict:
	entries = [e for e in read_log() if not e.get("dry_run")]
	now = now_utc()
	day_ago = now - timedelta(hours=24)
	month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

	def ts(e):
		return datetime.fromisoformat(e["ts"])

	last_24h = [e for e in entries if ts(e) >= day_ago]
	this_month = [e for e in entries if ts(e) >= month_start]
	return {
		"total_logged": len(entries),
		"last_24h": len(last_24h),
		"last_24h_token_requests": sum(1 for e in last_24h if e.get("token")),
		"this_month": len(this_month),
		"daily_quota": DAILY_QUOTA,
		"monthly_quota": MONTHLY_QUOTA,
	}


# --------------------------------------------------------------------------- http


class Client:
	def __init__(self, cfg: dict, dry_run: bool = False):
		self.cfg = cfg
		self.dry_run = dry_run
		self._last_request_at = 0.0
		self.requests_made = 0

	def _throttle(self) -> None:
		wait = MIN_INTERVAL_SEC - (time.monotonic() - self._last_request_at)
		if wait > 0:
			time.sleep(wait)
		self._last_request_at = time.monotonic()

	def _raw(self, method: str, url: str, headers: dict, body: bytes | None, is_token: bool) -> dict:
		parsed = urllib.parse.urlsplit(url)
		log_path = parsed.path + ("?" + parsed.query if parsed.query else "")
		entry = {
			"ts": now_utc().isoformat(),
			"method": method,
			"path": log_path,
			"token": is_token,
			"dry_run": self.dry_run,
		}
		if self.dry_run:
			print("[dry-run] %s %s" % (method, log_path))
			entry["status"] = None
			append_log(entry)
			return {"status": None, "headers": {}, "body": None, "url": log_path, "dry_run": True}

		self._throttle()
		req = urllib.request.Request(url, data=body, method=method, headers=headers)
		started = time.monotonic()
		try:
			with urllib.request.urlopen(req, timeout=60) as resp:
				status = resp.status
				resp_headers = dict(resp.headers.items())
				raw = resp.read()
		except urllib.error.HTTPError as exc:
			status = exc.code
			resp_headers = dict(exc.headers.items()) if exc.headers else {}
			raw = exc.read() or b""
		except urllib.error.URLError as exc:
			entry["status"] = "network_error"
			entry["error"] = str(exc.reason)
			append_log(entry)
			raise ProbeError("Сетевая ошибка: %s" % exc.reason)
		self.requests_made += 1
		entry["status"] = status
		entry["elapsed_ms"] = int((time.monotonic() - started) * 1000)
		append_log(entry)

		text = raw.decode("utf-8", errors="replace")
		try:
			parsed_body = json.loads(text) if text.strip() else None
		except ValueError:
			parsed_body = text
		resp_headers.pop("Set-Cookie", None)
		return {"status": status, "headers": resp_headers, "body": parsed_body, "url": log_path}

	# -- auth

	def token(self) -> str:
		if TOKEN_FILE.exists():
			cached = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
			if cached.get("org_id") == self.cfg["org_id"] and cached.get("expires_at", 0) > time.time() + 60:
				return cached["access_token"]
		if self.dry_run:
			return "DRY-RUN-TOKEN"
		form = urllib.parse.urlencode(
			{
				"grant_type": "password",
				"client_id": self.cfg["client_id"],
				"client_secret": self.cfg["client_secret"],
				"username": self.cfg["username"],
				"password": self.cfg["password"],
				"scope": "minimax.rs",
			}
		).encode()
		res = self._raw(
			"POST",
			self.cfg["token_url"],
			{"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
			form,
			is_token=True,
		)
		body = res["body"]
		if res["status"] != 200 or not isinstance(body, dict) or "access_token" not in body:
			raise ProbeError("Не удалось получить токен: HTTP %s %s" % (res["status"], mask_secrets(body)))
		expires_in = int(body.get("expires_in") or 0)
		PROBE_DIR.mkdir(exist_ok=True)
		TOKEN_FILE.write_text(
			json.dumps(
				{
					"access_token": body["access_token"],
					"expires_at": time.time() + expires_in,
					"org_id": self.cfg["org_id"],
				}
			),
			encoding="utf-8",
		)
		os.chmod(TOKEN_FILE, 0o600)
		# Метаданные токена (без самих значений) — полезный факт для G13.
		save_fixture(
			"t1_token_meta",
			{
				"status": res["status"],
				"headers": res["headers"],
				"body": mask_secrets(body),
				"url": res["url"],
			},
			method="POST",
			org_id=self.cfg["org_id"],
		)
		return body["access_token"]

	# -- api

	def url_for(self, path: str, query: dict | None, org_scoped: bool) -> str:
		if org_scoped and not path.startswith("/"):
			path = "/api/orgs/%s/%s" % (self.cfg["org_id"], path)
		elif not path.startswith("/"):
			path = "/" + path
		url = self.cfg["base_url"] + path
		if query:
			url += "?" + urllib.parse.urlencode(query)
		return url

	def call(self, method: str, path: str, query: dict | None = None, payload=None, org_scoped=True) -> dict:
		url = self.url_for(path, query, org_scoped)
		guard_org_in_url(url, self.cfg.get("blocked_orgs") or set())
		headers = {"Authorization": "Bearer " + self.token(), "Accept": "application/json"}
		body = None
		if payload is not None:
			body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
			headers["Content-Type"] = "application/json"
		return self._raw(method, url, headers, body, is_token=False)


def guard_org_in_url(url: str, blocked_orgs: set) -> None:
	for blocked in blocked_orgs:
		if "/orgs/%s/" % blocked in url or "/org/%s/" % blocked in url:
			raise ProbeError("Запрос к заблокированной организации %s отклонён: %s" % (blocked, url))


# --------------------------------------------------------------------------- fixtures


SECRET_KEYS = {"access_token", "refresh_token", "id_token", "password", "client_secret"}


def mask_secrets(obj):
	if isinstance(obj, dict):
		return {k: ("***" if k.lower() in SECRET_KEYS else mask_secrets(v)) for k, v in obj.items()}
	if isinstance(obj, list):
		return [mask_secrets(v) for v in obj]
	return obj


def save_fixture(name: str, res: dict, method: str, org_id: str, note: str | None = None) -> Path | None:
	if res.get("dry_run"):
		return None
	FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
	path = FIXTURE_DIR / ("%s.json" % name)
	if path.exists():
		stamp = now_utc().strftime("%Y%m%dT%H%M%S")
		path = FIXTURE_DIR / ("%s__%s.json" % (name, stamp))
	envelope = {
		"_probe": {
			"captured_at": now_utc().isoformat(),
			"org_id": org_id,
			"method": method,
			"url": res.get("url"),
			"status": res.get("status"),
			"headers": res.get("headers"),
			"note": note,
		},
		"body": mask_secrets(res.get("body")),
	}
	path.write_text(json.dumps(envelope, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
	return path


def load_body(path: str):
	data = json.loads(Path(path).read_text(encoding="utf-8"))
	if isinstance(data, dict) and "_probe" in data and "body" in data:
		return data["body"]
	return data


def report(name: str, res: dict, saved: Path | None) -> None:
	status = res.get("status")
	body = res.get("body")
	shape = type(body).__name__
	if isinstance(body, dict):
		if "Rows" in body:
			shape = "list: %s rows of TotalRows=%s" % (len(body.get("Rows") or []), body.get("TotalRows"))
		else:
			shape = "object: %d keys" % len(body)
	elif isinstance(body, list):
		shape = "array: %d items" % len(body)
	where = saved.relative_to(REPO_ROOT) if saved else "-"
	print("%-28s HTTP %-4s %-40s -> %s" % (name, status, shape, where))


# --------------------------------------------------------------------------- commands


def parse_query(pairs: list | None) -> dict:
	query = {}
	for pair in pairs or []:
		if "=" not in pair:
			raise ProbeError("Параметр query должен быть KEY=VALUE: %s" % pair)
		key, _, value = pair.partition("=")
		query[key] = value
	return query


def resolve_query(query: dict) -> dict:
	today = now_utc().date().isoformat()
	return {k: (today if v == "TODAY" else v) for k, v in query.items()}


def require_yes(args) -> None:
	if not args.yes:
		raise ProbeError("Пишущий запрос: добавьте --yes, чтобы подтвердить.")


def cmd_token(args, cfg) -> None:
	client = Client(cfg, dry_run=args.dry_run)
	if TOKEN_FILE.exists():
		TOKEN_FILE.unlink()
	client.token()
	print("Токен получен и закэширован в .probe/token.json (метаданные -> t1_token_meta).")


def cmd_get(args, cfg) -> None:
	client = Client(cfg, dry_run=args.dry_run)
	res = client.call("GET", args.path, resolve_query(parse_query(args.query)), org_scoped=not args.raw_path)
	saved = save_fixture(args.save, res, "GET", cfg["org_id"], note=args.note)
	report(args.save, res, saved)


def cmd_recon(args, cfg) -> None:
	client = Client(cfg, dry_run=args.dry_run)
	for name, path, query, org_scoped in RECON_REQUESTS:
		if args.only and name not in args.only:
			continue
		res = client.call("GET", path, resolve_query(query), org_scoped=org_scoped)
		saved = save_fixture(name, res, "GET", cfg["org_id"])
		report(name, res, saved)
	print("Запросов в этом запуске: %d" % client.requests_made)


def find_placeholders(obj, path="$") -> list:
	found = []
	if isinstance(obj, dict):
		for k, v in obj.items():
			found += find_placeholders(v, "%s.%s" % (path, k))
	elif isinstance(obj, list):
		for i, v in enumerate(obj):
			found += find_placeholders(v, "%s[%d]" % (path, i))
	elif isinstance(obj, str) and "<FILL" in obj:
		found.append(path)
	return found


def cmd_post(args, cfg) -> None:
	require_yes(args)
	payload = json.loads(Path(args.payload).read_text(encoding="utf-8"))
	payload.pop("_comment", None)
	holes = find_placeholders(payload)
	if holes:
		raise ProbeError("В payload остались незаполненные поля <FILL...>: %s" % ", ".join(holes))
	client = Client(cfg, dry_run=args.dry_run)
	res = client.call("POST", args.path, payload=payload)
	saved = save_fixture(args.save, res, "POST", cfg["org_id"], note=args.note)
	report(args.save, res, saved)
	if res.get("headers", {}).get("Location"):
		print("Location: %s" % res["headers"]["Location"])


def cmd_action(args, cfg) -> None:
	require_yes(args)
	if args.action not in ALLOWED_ACTIONS:
		raise ProbeError(
			"Действие '%s' запрещено (D3). Разрешены: %s" % (args.action, ", ".join(sorted(ALLOWED_ACTIONS)))
		)
	client = Client(cfg, dry_run=args.dry_run)
	row_version = args.row_version
	if not row_version:
		before = client.call("GET", "%s/%s" % (args.resource, args.id))
		save_fixture(args.save + "_before", before, "GET", cfg["org_id"])
		row_version = (before.get("body") or {}).get("RowVersion") if not before.get("dry_run") else "DRY"
		if not row_version:
			raise ProbeError("Не удалось получить RowVersion документа %s" % args.id)
	res = client.call(
		"PUT",
		"%s/%s/actions/%s" % (args.resource, args.id, args.action),
		{"rowVersion": row_version},
	)
	saved = save_fixture(args.save, res, "PUT", cfg["org_id"], note=args.note)
	report(args.save, res, saved)


def flatten(obj, prefix="") -> dict:
	out = {}
	if isinstance(obj, dict):
		for k, v in obj.items():
			out.update(flatten(v, "%s.%s" % (prefix, k) if prefix else k))
	elif isinstance(obj, list):
		if not obj:
			out[prefix] = []
		for i, v in enumerate(obj):
			out.update(flatten(v, "%s[%d]" % (prefix, i)))
	else:
		out[prefix] = obj
	return out


def cmd_diff(args, _cfg=None) -> None:
	a = flatten(load_body(args.a))
	b = flatten(load_body(args.b))
	ignore = tuple(args.ignore or ())
	changed = 0
	for key in sorted(set(a) | set(b)):
		if ignore and any(part in key for part in ignore):
			continue
		if key not in a:
			print("+ %s = %r" % (key, b[key]))
		elif key not in b:
			print("- %s = %r" % (key, a[key]))
		elif a[key] != b[key]:
			print("~ %s: %r -> %r" % (key, a[key], b[key]))
		else:
			continue
		changed += 1
	print("Отличий: %d" % changed)


def cmd_quota(_args, _cfg=None) -> None:
	print(json.dumps(quota_summary(), indent=2, ensure_ascii=False))


# --------------------------------------------------------------------------- cli


def build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(description="Minimax RS API probe (только тестовая организация)")
	parser.add_argument("--dry-run", action="store_true", help="Показать запросы без отправки в сеть")
	sub = parser.add_subparsers(dest="command", required=True)

	sub.add_parser("token", help="T1: получить токен (метаданные сохраняются)")

	p = sub.add_parser("get", help="GET с сохранением фикстуры")
	p.add_argument("path", help="Путь относительно /api/orgs/{org}/, например issuedinvoices/123")
	p.add_argument("--save", required=True, help="Имя фикстуры без .json")
	p.add_argument("-q", "--query", action="append", help="KEY=VALUE (можно несколько; VALUE=TODAY -> дата)")
	p.add_argument("--raw-path", action="store_true", help="Путь абсолютный (/api/...), без org")
	p.add_argument("--note", help="Заметка в фикстуру")

	p = sub.add_parser("recon", help="T2: справочники и списки тестовой организации")
	p.add_argument("--only", nargs="*", help="Только указанные имена фикстур")

	p = sub.add_parser("post", help="POST JSON (пишущий)")
	p.add_argument("path", help="Например issuedinvoices")
	p.add_argument("--payload", required=True)
	p.add_argument("--save", required=True)
	p.add_argument("--note")
	p.add_argument("--yes", action="store_true")

	p = sub.add_parser("action", help="PUT .../{id}/actions/{action} (пишущий, только allowlist)")
	p.add_argument("id")
	p.add_argument("action", help="Разрешены: " + ", ".join(sorted(ALLOWED_ACTIONS)))
	p.add_argument("--resource", default="issuedinvoices")
	p.add_argument("--row-version", help="Если не задан — сначала GET документа (+1 запрос)")
	p.add_argument("--save", required=True)
	p.add_argument("--note")
	p.add_argument("--yes", action="store_true")

	p = sub.add_parser("diff", help="Сравнить две фикстуры (0 запросов)")
	p.add_argument("a")
	p.add_argument("b")
	p.add_argument("--ignore", nargs="*", help="Игнорировать ключи, содержащие эти подстроки")

	sub.add_parser("quota", help="Расход запросов по журналу (0 запросов)")
	return parser


OFFLINE_COMMANDS = {"diff": cmd_diff, "quota": cmd_quota}
ONLINE_COMMANDS = {
	"token": cmd_token,
	"get": cmd_get,
	"recon": cmd_recon,
	"post": cmd_post,
	"action": cmd_action,
}


def main(argv: list | None = None) -> int:
	args = build_parser().parse_args(argv)
	try:
		if args.command in OFFLINE_COMMANDS:
			OFFLINE_COMMANDS[args.command](args)
			return 0
		cfg = load_config(require_credentials=not args.dry_run)
		ONLINE_COMMANDS[args.command](args, cfg)
		summary = quota_summary()
		print("Квота (по журналу): 24ч %s/%s, месяц %s/%s" % (
			summary["last_24h"], DAILY_QUOTA, summary["this_month"], MONTHLY_QUOTA,
		))
		return 0
	except ProbeError as exc:
		print("ОШИБКА: %s" % exc, file=sys.stderr)
		return 2


if __name__ == "__main__":
	sys.exit(main())
