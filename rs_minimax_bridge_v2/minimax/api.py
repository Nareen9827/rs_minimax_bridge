"""Thin Minimax RS API endpoint wrappers.

Every function takes `transport` explicitly so production and tests share the same code.
"""

from __future__ import annotations

from typing import Any, Callable, TypeVar

from .schemas import (
	Currency,
	Customer,
	DocumentNumbering,
	IssuedInvoice,
	Item,
	JournalEntry,
	PagedResult,
	PaymentMethod,
	PdfAttachment,
	ReceivedInvoice,
	ReceivedInvoiceAttachment,
	ReportTemplate,
	UserOrganisation,
	VatRate,
	Warehouse,
)
from .transport import MinimaxError, Transport, extract_id_from_location

T = TypeVar("T")


def _parse_page(body: Any, item_parser: Callable[[dict[str, Any]], T]) -> PagedResult[T]:
	if isinstance(body, list):
		rows = [item_parser(r) for r in body]
		return PagedResult(rows=rows, total_rows=len(rows), current_page=1, page_size=len(rows))
	if not isinstance(body, dict):
		raise MinimaxError(f"Expected paged object or list, got {type(body).__name__}")
	rows = [item_parser(r) for r in (body.get("Rows") or [])]
	total = body.get("TotalRows")
	return PagedResult(
		rows=rows,
		total_rows=int(total) if total is not None else len(rows),
		current_page=int(body.get("CurrentPageNumber") or 1),
		page_size=int(body.get("PageSize") or len(rows)),
	)


# --------------------------------------------------------------------------- Issued Invoices


def list_issued_invoices(
	transport: Transport,
	*,
	page: int = 1,
	page_size: int = 100,
	status: str | None = None,
	is_background: bool = False,
) -> PagedResult[IssuedInvoice]:
	query: dict[str, Any] = {"CurrentPage": page, "PageSize": page_size}
	if status is not None:
		query["Status"] = status
	resp = transport.request("GET", "issuedinvoices", query=query, is_background=is_background)
	return _parse_page(resp.body, IssuedInvoice.from_dict)


def get_issued_invoice(
	transport: Transport,
	issued_invoice_id: int,
	*,
	is_background: bool = False,
) -> IssuedInvoice:
	resp = transport.request("GET", f"issuedinvoices/{issued_invoice_id}", is_background=is_background)
	return IssuedInvoice.from_dict(resp.body)


def create_issued_invoice(
	transport: Transport,
	payload: dict[str, Any],
	*,
	is_background: bool = False,
) -> int:
	resp = transport.request("POST", "issuedinvoices", json_body=payload, is_background=is_background)
	created_id = extract_id_from_location(resp.headers)
	if created_id is None:
		raise MinimaxError("POST issuedinvoices succeeded without Location header ID")
	return created_id


def delete_issued_invoice(
	transport: Transport,
	issued_invoice_id: int,
	*,
	is_background: bool = False,
) -> None:
	# Verified in t21_delete_draft.json (HTTP 200, body=[] on Status="O" draft).
	transport.request("DELETE", f"issuedinvoices/{issued_invoice_id}", is_background=is_background)


def issue_invoice(
	transport: Transport,
	issued_invoice_id: int,
	row_version: str,
	*,
	generate_pdf: bool = False,
	is_background: bool = False,
) -> IssuedInvoice:
	action = "issueAndGeneratepdf" if generate_pdf else "issue"
	resp = transport.request(
		"PUT",
		f"issuedinvoices/{issued_invoice_id}/actions/{action}",
		query={"rowVersion": row_version},
		is_background=is_background,
	)
	data = (resp.body or {}).get("Data") if isinstance(resp.body, dict) else None
	if not isinstance(data, dict):
		raise MinimaxError(f"Action '{action}' returned no Data object: {resp.body}")
	return IssuedInvoice.from_dict(data)


def generate_invoice_pdf(
	transport: Transport,
	issued_invoice_id: int,
	row_version: str,
	*,
	is_background: bool = False,
) -> PdfAttachment:
	resp = transport.request(
		"PUT",
		f"issuedinvoices/{issued_invoice_id}/actions/generatepdf",
		query={"rowVersion": row_version},
		is_background=is_background,
	)
	data = (resp.body or {}).get("Data") if isinstance(resp.body, dict) else None
	if not isinstance(data, dict):
		raise MinimaxError(f"Action 'generatepdf' returned no Data object: {resp.body}")
	return PdfAttachment.from_dict(data)


# --------------------------------------------------------------------------- Received Invoices


def list_received_invoices(
	transport: Transport,
	*,
	page: int = 1,
	page_size: int = 100,
	is_background: bool = False,
) -> PagedResult[ReceivedInvoice]:
	resp = transport.request(
		"GET",
		"receivedinvoices",
		query={"CurrentPage": page, "PageSize": page_size},
		is_background=is_background,
	)
	return _parse_page(resp.body, ReceivedInvoice.from_dict)


def get_received_invoice(
	transport: Transport,
	received_invoice_id: int,
	*,
	is_background: bool = False,
) -> ReceivedInvoice:
	resp = transport.request("GET", f"receivedinvoices/{received_invoice_id}", is_background=is_background)
	return ReceivedInvoice.from_dict(resp.body)


def list_received_invoice_attachments(
	transport: Transport,
	received_invoice_id: int,
	*,
	is_background: bool = False,
) -> list[ReceivedInvoiceAttachment]:
	resp = transport.request(
		"GET",
		f"receivedinvoices/{received_invoice_id}/attachments",
		is_background=is_background,
	)
	body = resp.body
	if isinstance(body, list):
		return [ReceivedInvoiceAttachment.from_dict(r) for r in body if isinstance(r, dict)]
	if isinstance(body, dict):
		rows = body.get("Rows") or []
		return [ReceivedInvoiceAttachment.from_dict(r) for r in rows if isinstance(r, dict)]
	return []


def list_journal_entries(
	transport: Transport,
	*,
	page: int = 1,
	page_size: int = 1000,
	is_background: bool = False,
) -> PagedResult[JournalEntry]:
	resp = transport.request(
		"GET",
		"journals/journal-entries",
		query={"CurrentPage": page, "PageSize": page_size},
		is_background=is_background,
	)
	return _parse_page(resp.body, JournalEntry.from_dict)


# --------------------------------------------------------------------------- Masterdata & Reference


def list_customers(
	transport: Transport,
	*,
	page: int = 1,
	page_size: int = 1000,
	is_background: bool = False,
) -> PagedResult[Customer]:
	resp = transport.request(
		"GET",
		"customers",
		query={"CurrentPage": page, "PageSize": page_size},
		is_background=is_background,
	)
	return _parse_page(resp.body, Customer.from_dict)


def get_customer(transport: Transport, customer_id: int, *, is_background: bool = False) -> Customer:
	resp = transport.request("GET", f"customers/{customer_id}", is_background=is_background)
	return Customer.from_dict(resp.body)


def create_customer(
	transport: Transport,
	payload: dict[str, Any],
	*,
	is_background: bool = False,
) -> int:
	resp = transport.request("POST", "customers", json_body=payload, is_background=is_background)
	created_id = extract_id_from_location(resp.headers)
	if created_id is None:
		raise MinimaxError("POST customers succeeded without Location header ID")
	return created_id


def list_items(
	transport: Transport,
	*,
	page: int = 1,
	page_size: int = 1000,
	is_background: bool = False,
) -> PagedResult[Item]:
	resp = transport.request(
		"GET",
		"items",
		query={"CurrentPage": page, "PageSize": page_size},
		is_background=is_background,
	)
	return _parse_page(resp.body, Item.from_dict)


def get_item(transport: Transport, item_id: int, *, is_background: bool = False) -> Item:
	resp = transport.request("GET", f"items/{item_id}", is_background=is_background)
	return Item.from_dict(resp.body)


def create_item(
	transport: Transport,
	payload: dict[str, Any],
	*,
	is_background: bool = False,
) -> int:
	resp = transport.request("POST", "items", json_body=payload, is_background=is_background)
	created_id = extract_id_from_location(resp.headers)
	if created_id is None:
		raise MinimaxError("POST items succeeded without Location header ID")
	return created_id


def list_vat_rates(
	transport: Transport,
	*,
	page: int = 1,
	page_size: int = 1000,
	is_background: bool = False,
) -> PagedResult[VatRate]:
	resp = transport.request(
		"GET",
		"vatrates",
		query={"CurrentPage": page, "PageSize": page_size},
		is_background=is_background,
	)
	return _parse_page(resp.body, VatRate.from_dict)


def list_payment_methods(
	transport: Transport,
	*,
	page: int = 1,
	page_size: int = 1000,
	is_background: bool = False,
) -> PagedResult[PaymentMethod]:
	resp = transport.request(
		"GET",
		"paymentmethods",
		query={"CurrentPage": page, "PageSize": page_size},
		is_background=is_background,
	)
	return _parse_page(resp.body, PaymentMethod.from_dict)


def list_report_templates(
	transport: Transport,
	*,
	page: int = 1,
	page_size: int = 1000,
	is_background: bool = False,
) -> PagedResult[ReportTemplate]:
	resp = transport.request(
		"GET",
		"report-templates",
		query={"CurrentPage": page, "PageSize": page_size},
		is_background=is_background,
	)
	return _parse_page(resp.body, ReportTemplate.from_dict)


def list_document_numbering(
	transport: Transport,
	*,
	page: int = 1,
	page_size: int = 1000,
	is_background: bool = False,
) -> PagedResult[DocumentNumbering]:
	resp = transport.request(
		"GET",
		"document-numbering",
		query={"CurrentPage": page, "PageSize": page_size},
		is_background=is_background,
	)
	return _parse_page(resp.body, DocumentNumbering.from_dict)


def list_warehouses(
	transport: Transport,
	*,
	page: int = 1,
	page_size: int = 1000,
	is_background: bool = False,
) -> PagedResult[Warehouse]:
	resp = transport.request(
		"GET",
		"warehouses",
		query={"CurrentPage": page, "PageSize": page_size},
		is_background=is_background,
	)
	return _parse_page(resp.body, Warehouse.from_dict)


def list_currencies(
	transport: Transport,
	*,
	page: int = 1,
	page_size: int = 1000,
	is_background: bool = False,
) -> PagedResult[Currency]:
	resp = transport.request(
		"GET",
		"currencies",
		query={"CurrentPage": page, "PageSize": page_size},
		is_background=is_background,
	)
	return _parse_page(resp.body, Currency.from_dict)


def list_current_user_orgs(transport: Transport) -> PagedResult[UserOrganisation]:
	resp = transport.request("GET", "/api/currentuser/orgs", org_scoped=False)
	return _parse_page(resp.body, UserOrganisation.from_dict)
