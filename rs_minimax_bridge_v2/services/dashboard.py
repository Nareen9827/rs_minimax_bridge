"""Dashboard and Number Card helpers for Minimax RS."""

from __future__ import annotations

from datetime import timedelta
from typing import Any


def get_24h_api_quota_usage(company: str | None = None) -> dict[str, Any]:
	"""Return 24-hour Minimax API request count for Custom Number Card."""
	import frappe
	from frappe.utils import now_datetime

	day_ago = now_datetime() - timedelta(hours=24)
	filters: dict[str, Any] = {"timestamp": (">=", day_ago)}
	route_options: dict[str, Any] = {}
	if company:
		filters["company"] = company
		route_options["company"] = company

	count = int(frappe.db.count("Minimax API Log", filters=filters) or 0)
	return {
		"value": count,
		"fieldtype": "Int",
		"route": ["List", "Minimax API Log"],
		"route_options": route_options,
	}


try:
	import frappe as _frappe

	get_24h_api_quota_usage = _frappe.whitelist()(get_24h_api_quota_usage)
except ImportError:
	# Allows pure Python unit test runner outside Frappe container to import this module cleanly.
	pass
