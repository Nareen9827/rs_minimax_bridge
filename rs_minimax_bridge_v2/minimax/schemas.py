"""Tolerant dataclasses for Minimax RS API payloads and responses.

Handles observed API quirks without mutating raw semantics:
- Control characters (e.g. '\\b') and trailing spaces in string fields
- 'Analytics' (list) vs 'Analytic' (detail)
- 'OptionalCustumerDataType' / 'OptionalCustumerData' (API spelling)
- 'Title' (GET /items list) vs 'Name' (GET /items/{id} detail)
- Empty UnitOfMeasurement ("") and unknown enum strings preserved as-is
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

T = TypeVar("T")

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean_str(value: Any) -> str | None:
	if value is None:
		return None
	text = _CONTROL_CHARS_RE.sub("", str(value))
	return text.strip()


def _float(value: Any, default: float = 0.0) -> float:
	if value is None:
		return default
	return float(value)


def _opt_int(value: Any) -> int | None:
	if value is None:
		return None
	return int(value)


@dataclass(frozen=True)
class Ref:
	id: int
	name: str | None = None
	resource_url: str | None = None

	@classmethod
	def from_dict(cls, data: dict[str, Any] | None) -> Ref | None:
		if not data or data.get("ID") is None:
			return None
		return cls(
			id=int(data["ID"]),
			name=clean_str(data.get("Name")),
			resource_url=clean_str(data.get("ResourceUrl")),
		)

	def to_id_ref(self) -> dict[str, int]:
		return {"ID": self.id}


@dataclass(frozen=True)
class PagedResult(Generic[T]):
	rows: list[T]
	total_rows: int
	current_page: int
	page_size: int


@dataclass(frozen=True)
class UserOrganisation:
	organisation: Ref
	api_access: bool
	mobile_access: bool

	@classmethod
	def from_dict(cls, data: dict[str, Any]) -> UserOrganisation:
		org = Ref.from_dict(data.get("Organisation"))
		if org is None:
			raise ValueError(f"Missing Organisation in currentuser/orgs row: {data}")
		return cls(
			organisation=org,
			api_access=clean_str(data.get("APIAccess")) == "D",
			mobile_access=clean_str(data.get("MobileAccess")) == "D",
		)


@dataclass(frozen=True)
class IssuedInvoiceRow:
	row_id: int | None
	item: Ref | None
	item_name: str | None
	row_number: int
	item_code: str | None
	description: str | None
	quantity: float
	unit_of_measurement: str
	price: float
	price_with_vat: float
	vat_percent: float
	discount: float
	discount_percent: float
	value: float
	vat_rate: Ref | None
	warehouse: Ref | None
	vat_accounting_type: str | None
	tax_exemption_reason_code: str | None
	advance_payment_row: Ref | None

	@classmethod
	def from_dict(cls, data: dict[str, Any]) -> IssuedInvoiceRow:
		return cls(
			row_id=_opt_int(data.get("IssuedInvoiceRowId")),
			item=Ref.from_dict(data.get("Item")),
			item_name=clean_str(data.get("ItemName")),
			row_number=int(data.get("RowNumber") or 0),
			item_code=clean_str(data.get("ItemCode")),
			description=clean_str(data.get("Description")),
			quantity=_float(data.get("Quantity")),
			unit_of_measurement=clean_str(data.get("UnitOfMeasurement")) or "",
			price=_float(data.get("Price")),
			price_with_vat=_float(data.get("PriceWithVAT")),
			vat_percent=_float(data.get("VATPercent")),
			discount=_float(data.get("Discount")),
			discount_percent=_float(data.get("DiscountPercent")),
			value=_float(data.get("Value")),
			vat_rate=Ref.from_dict(data.get("VatRate")),
			warehouse=Ref.from_dict(data.get("Warehouse")),
			vat_accounting_type=clean_str(data.get("VatAccountingType")),
			tax_exemption_reason_code=clean_str(data.get("TaxExemptionReasonCode")),
			advance_payment_row=Ref.from_dict(data.get("AdvancePaymentIssuedInvoiceRow")),
		)


@dataclass(frozen=True)
class IssuedInvoicePaymentMethod:
	payment_method_row_id: int | None
	payment_method: Ref | None
	amount: float
	amount_domestic: float
	already_paid: str | None

	@classmethod
	def from_dict(cls, data: dict[str, Any]) -> IssuedInvoicePaymentMethod:
		return cls(
			payment_method_row_id=_opt_int(data.get("IssuedInvoicePaymentMethodId")),
			payment_method=Ref.from_dict(data.get("PaymentMethod")),
			amount=_float(data.get("Amount")),
			amount_domestic=_float(data.get("AmountInDomesticCurrency")),
			already_paid=clean_str(data.get("AlreadyPaid")),
		)


@dataclass(frozen=True)
class IssuedInvoice:
	issued_invoice_id: int
	invoice_type: str | None
	year: int | None
	invoice_number: int | None
	numbering: str | None
	document_numbering: Ref | None
	customer: Ref | None
	date_issued: str | None
	date_transaction: str | None
	date_due: str | None
	currency: Ref | None
	analytic: Ref | None
	status: str | None
	payment_status: str | None
	invoice_value: float
	paid_value: float
	exchange_rate: float
	document_reference: str | None
	payment_reference: str | None
	notes: str | None
	forward_to_sef: str | None
	forward_to_crf: str | None
	invoice_attachment: Ref | None
	einvoice_attachment: Ref | None
	document: Ref | None
	optional_customer_data_type: str | None
	optional_customer_data: str | None
	record_dt_modified: str | None
	row_version: str | None
	rows: list[IssuedInvoiceRow] = field(default_factory=list)
	payment_methods: list[IssuedInvoicePaymentMethod] = field(default_factory=list)
	date_transaction_from: str | None = None
	date_credit_note: str | None = None
	invoice_for_period: str | None = None
	original_document_type: str | None = None
	original_document_date: str | None = None
	reverse_reason: str | None = None
	debit_note: str | None = None
	debit_note_basis: str | None = None
	debit_note_basis_date: str | None = None
	has_einvoice_field: bool = False

	@classmethod
	def from_dict(cls, data: dict[str, Any]) -> IssuedInvoice:
		# List uses "Analytics", detail uses "Analytic".
		analytic = Ref.from_dict(data.get("Analytic") or data.get("Analytics"))
		return cls(
			issued_invoice_id=int(data["IssuedInvoiceId"]),
			invoice_type=clean_str(data.get("InvoiceType")),
			year=_opt_int(data.get("Year")),
			invoice_number=_opt_int(data.get("InvoiceNumber")),
			numbering=clean_str(data.get("Numbering")),
			document_numbering=Ref.from_dict(data.get("DocumentNumbering")),
			customer=Ref.from_dict(data.get("Customer")),
			date_issued=clean_str(data.get("DateIssued")),
			date_transaction=clean_str(data.get("DateTransaction")),
			date_due=clean_str(data.get("DateDue")),
			currency=Ref.from_dict(data.get("Currency")),
			analytic=analytic,
			status=clean_str(data.get("Status")),
			payment_status=clean_str(data.get("PaymentStatus")),
			invoice_value=_float(data.get("InvoiceValue")),
			paid_value=_float(data.get("PaidValue")),
			exchange_rate=_float(data.get("ExchangeRate"), default=1.0),
			document_reference=clean_str(data.get("DocumentReference")),
			payment_reference=clean_str(data.get("PaymentReference")),
			notes=clean_str(data.get("Notes")),
			forward_to_sef=clean_str(data.get("ForwardToSEF")),
			forward_to_crf=clean_str(data.get("ForwardToCRF")),
			invoice_attachment=Ref.from_dict(data.get("InvoiceAttachment")),
			einvoice_attachment=Ref.from_dict(data.get("EInvoiceAttachment")),
			document=Ref.from_dict(data.get("Document")),
			optional_customer_data_type=clean_str(data.get("OptionalCustumerDataType")),
			optional_customer_data=clean_str(data.get("OptionalCustumerData")),
			record_dt_modified=clean_str(data.get("RecordDtModified")),
			row_version=clean_str(data.get("RowVersion")),
			rows=[IssuedInvoiceRow.from_dict(r) for r in (data.get("IssuedInvoiceRows") or [])],
			payment_methods=[
				IssuedInvoicePaymentMethod.from_dict(pm)
				for pm in (data.get("IssuedInvoicePaymentMethods") or [])
			],
			date_transaction_from=clean_str(data.get("DateTransactionFrom")),
			date_credit_note=clean_str(data.get("DateCreditNote")),
			invoice_for_period=clean_str(data.get("InvoiceForPeriod")),
			original_document_type=clean_str(data.get("OriginalDocumentType")),
			original_document_date=clean_str(data.get("OriginalDocumentDate")),
			reverse_reason=clean_str(data.get("ReverseReason")),
			debit_note=clean_str(data.get("DebitNote")),
			debit_note_basis=clean_str(data.get("DebitNoteBasis")),
			debit_note_basis_date=clean_str(data.get("DebitNoteBasisDate")),
			has_einvoice_field=("EInvoiceAttachment" in data),
		)

	@property
	def display_number(self) -> str | None:
		if self.year is None or self.invoice_number is None:
			return None
		prefix = self.numbering or (self.document_numbering.name if self.document_numbering else "") or ""
		return f"{prefix}{self.year}-{self.invoice_number}"


@dataclass(frozen=True)
class ReceivedInvoice:
	received_invoice_id: int
	year: int | None
	invoice_number: int | None
	document_numbering: Ref | None
	document_reference: str | None
	customer: Ref | None
	currency: Ref | None
	date_issued: str | None
	date_transaction: str | None
	date_due: str | None
	date_received: str | None
	invoice_amount: float
	invoice_amount_domestic: float
	status: str | None
	payment_status: str | None
	invoice_value: float
	paid_value: float
	notes: str | None
	record_dt_modified: str | None
	row_version: str | None

	@classmethod
	def from_dict(cls, data: dict[str, Any]) -> ReceivedInvoice:
		amount = _float(data.get("InvoiceAmount"))
		return cls(
			received_invoice_id=int(data["ReceivedInvoiceId"]),
			year=_opt_int(data.get("Year")),
			invoice_number=_opt_int(data.get("InvoiceNumber")),
			document_numbering=Ref.from_dict(data.get("DocumentNumbering")),
			document_reference=clean_str(data.get("DocumentReference")),
			customer=Ref.from_dict(data.get("Customer")),
			currency=Ref.from_dict(data.get("Currency")),
			date_issued=clean_str(data.get("DateIssued")),
			date_transaction=clean_str(data.get("DateTransaction")),
			date_due=clean_str(data.get("DateDue")),
			date_received=clean_str(data.get("DateReceived")),
			invoice_amount=amount,
			invoice_amount_domestic=_float(data.get("InvoiceAmountDomesticCurrency"), default=amount),
			status=clean_str(data.get("Status")),
			payment_status=clean_str(data.get("PaymentStatus")),
			invoice_value=_float(data.get("InvoiceValue"), default=amount),
			paid_value=_float(data.get("PaidValue")),
			notes=clean_str(data.get("Notes")),
			record_dt_modified=clean_str(data.get("RecordDtModified")),
			row_version=clean_str(data.get("RowVersion")),
		)


@dataclass(frozen=True)
class Customer:
	customer_id: int
	name: str
	code: str | None
	address: str | None
	postal_code: str | None
	city: str | None
	country: Ref | None
	tax_number: str | None
	registration_number: str | None
	vat_identification_number: str | None
	subject_to_vat: str | None
	currency: Ref | None
	einvoice_issuing: str | None
	budget_user_number: str | None
	usage: str | None
	row_version: str | None

	@classmethod
	def from_dict(cls, data: dict[str, Any]) -> Customer:
		return cls(
			customer_id=int(data["CustomerId"]),
			name=clean_str(data.get("Name")) or "",
			code=clean_str(data.get("Code")),
			address=clean_str(data.get("Address")),
			postal_code=clean_str(data.get("PostalCode")),
			city=clean_str(data.get("City")),
			country=Ref.from_dict(data.get("Country")),
			tax_number=clean_str(data.get("TaxNumber")),
			registration_number=clean_str(data.get("RegistrationNumber")),
			vat_identification_number=clean_str(data.get("VATIdentificationNumber")),
			subject_to_vat=clean_str(data.get("SubjectToVAT")),
			currency=Ref.from_dict(data.get("Currency")),
			einvoice_issuing=clean_str(data.get("EInvoiceIssuing")),
			budget_user_number=clean_str(data.get("BudgetUserNumber")),
			usage=clean_str(data.get("Usage")),
			row_version=clean_str(data.get("RowVersion")),
		)


@dataclass(frozen=True)
class Item:
	item_id: int
	name: str
	code: str | None
	item_type: str | None
	unit_of_measurement: str
	vat_rate: Ref | None
	price: float
	currency: Ref | None
	usage: str | None

	@classmethod
	def from_dict(cls, data: dict[str, Any]) -> Item:
		# GET /items list uses "Title"; GET /items/{id} detail uses "Name".
		return cls(
			item_id=int(data["ItemId"]),
			name=clean_str(data.get("Name") or data.get("Title")) or "",
			code=clean_str(data.get("Code")),
			item_type=clean_str(data.get("ItemType")),
			unit_of_measurement=clean_str(data.get("UnitOfMeasurement")) or "",
			vat_rate=Ref.from_dict(data.get("VatRate")),
			price=_float(data.get("Price")),
			currency=Ref.from_dict(data.get("Currency")),
			usage=clean_str(data.get("Usage")),
		)


@dataclass(frozen=True)
class VatRate:
	vat_rate_id: int
	code: str
	percent: float

	@classmethod
	def from_dict(cls, data: dict[str, Any]) -> VatRate:
		return cls(
			vat_rate_id=int(data["VatRateId"]),
			code=clean_str(data.get("Code")) or "",
			percent=_float(data.get("Percent")),
		)


@dataclass(frozen=True)
class PaymentMethod:
	payment_method_id: int
	name: str
	type_code: str | None
	usage: str | None
	is_default: bool

	@classmethod
	def from_dict(cls, data: dict[str, Any]) -> PaymentMethod:
		return cls(
			payment_method_id=int(data["PaymentMethodId"]),
			name=clean_str(data.get("Name")) or "",
			type_code=clean_str(data.get("Type")),
			usage=clean_str(data.get("Usage")),
			is_default=clean_str(data.get("Default")) == "D",
		)


@dataclass(frozen=True)
class ReportTemplate:
	report_template_id: int
	name: str
	display_type: str | None
	is_default: bool

	@classmethod
	def from_dict(cls, data: dict[str, Any]) -> ReportTemplate:
		return cls(
			report_template_id=int(data["ReportTemplateId"]),
			name=clean_str(data.get("Name")) or "",
			display_type=clean_str(data.get("DisplayType")),
			is_default=clean_str(data.get("Default")) == "D",
		)


@dataclass(frozen=True)
class DocumentNumbering:
	# UNVERIFIED exact key names when non-empty (t2_document_numbering had TotalRows=0);
	# tolerantly accepts DocumentNumberingId or ID, Code or Name.
	document_numbering_id: int
	code: str
	name: str
	document_type: str | None

	@classmethod
	def from_dict(cls, data: dict[str, Any]) -> DocumentNumbering:
		raw_id = data.get("DocumentNumberingId") if data.get("DocumentNumberingId") is not None else data.get("ID")
		if raw_id is None:
			raise ValueError(f"Missing DocumentNumberingId/ID in row: {data}")
		code = clean_str(data.get("Code") or data.get("Name")) or ""
		name = clean_str(data.get("Name") or data.get("Code")) or code
		return cls(
			document_numbering_id=int(raw_id),
			code=code,
			name=name,
			document_type=clean_str(data.get("Document") or data.get("InvoiceType") or data.get("Type")),
		)


@dataclass(frozen=True)
class Warehouse:
	# UNVERIFIED exact key names when non-empty (t2_warehouses had TotalRows=0);
	# tolerantly accepts WarehouseId or ID.
	warehouse_id: int
	code: str | None
	name: str

	@classmethod
	def from_dict(cls, data: dict[str, Any]) -> Warehouse:
		raw_id = data.get("WarehouseId") if data.get("WarehouseId") is not None else data.get("ID")
		if raw_id is None:
			raise ValueError(f"Missing WarehouseId/ID in row: {data}")
		return cls(
			warehouse_id=int(raw_id),
			code=clean_str(data.get("Code")),
			name=clean_str(data.get("Name")) or "",
		)


@dataclass(frozen=True)
class Currency:
	currency_id: int
	code: str
	name: str

	@classmethod
	def from_dict(cls, data: dict[str, Any]) -> Currency:
		raw_id = data.get("CurrencyId") if data.get("CurrencyId") is not None else data.get("ID")
		if raw_id is None:
			raise ValueError(f"Missing CurrencyId/ID in row: {data}")
		return cls(
			currency_id=int(raw_id),
			code=clean_str(data.get("Code")) or "",
			name=clean_str(data.get("Name")) or "",
		)


@dataclass(frozen=True)
class PdfAttachment:
	attachment_id: int
	attachment_data_b64: str

	@classmethod
	def from_dict(cls, data: dict[str, Any]) -> PdfAttachment:
		return cls(
			attachment_id=int(data["AttachmentId"]),
			attachment_data_b64=str(data.get("AttachmentData") or ""),
		)


@dataclass(frozen=True)
class ReceivedInvoiceAttachment:
	attachment_id: int | None
	file_name: str
	mime_type: str | None
	attachment_data: str | None
	attachment_date: str | None

	@classmethod
	def from_dict(cls, data: dict[str, Any]) -> ReceivedInvoiceAttachment:
		raw_id = (
			data.get("AttachmentId")
			if data.get("AttachmentId") is not None
			else data.get("DocumentAttachmentId")
		)
		if raw_id is None:
			raw_id = data.get("ID")
		fname = clean_str(data.get("AttachmentFileName")) or clean_str(data.get("FileName")) or ""
		mime = clean_str(data.get("AttachmentMimeType")) or clean_str(data.get("MimeType"))
		att_data = data.get("AttachmentData")
		return cls(
			attachment_id=int(raw_id) if raw_id is not None else None,
			file_name=fname,
			mime_type=mime,
			attachment_data=str(att_data) if att_data else None,
			attachment_date=clean_str(data.get("AttachmentDate")),
		)


@dataclass(frozen=True)
class JournalEntry:
	journal_entry_id: int
	journal_id: int | None
	journal_type: str | None
	account_name: str | None
	customer_id: int | None
	currency_code: str | None
	description: str | None
	payment_reference: str | None
	debit: float
	credit: float
	debit_domestic: float
	credit_domestic: float

	@classmethod
	def from_dict(cls, data: dict[str, Any]) -> JournalEntry:
		journal = Ref.from_dict(data.get("Journal"))
		jtype = Ref.from_dict(data.get("JournalType"))
		account = Ref.from_dict(data.get("Account"))
		customer = Ref.from_dict(data.get("Customer"))
		currency = Ref.from_dict(data.get("Currency"))
		return cls(
			journal_entry_id=int(data["JournalEntryId"]),
			journal_id=journal.id if journal else None,
			journal_type=jtype.name if jtype else None,
			account_name=account.name if account else None,
			customer_id=customer.id if customer else None,
			currency_code=currency.name if currency else None,
			description=clean_str(data.get("Description")),
			payment_reference=clean_str(data.get("PaymentReference")),
			debit=_float(data.get("Debit")),
			credit=_float(data.get("Credit")),
			debit_domestic=_float(data.get("DebitInDomesticCurrency")),
			credit_domestic=_float(data.get("CreditInDomesticCurrency")),
		)
