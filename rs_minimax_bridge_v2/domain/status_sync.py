"""Pure status-sync logic for Minimax -> ERPNext (D5 payment source abstraction)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from ..minimax.schemas import IssuedInvoice
from .invoice_math import (
	calculate_draft_domestic_total,
	expected_minimax_domestic_total,
	reconcile_grand_total,
	round2,
)


class NormalizedPaymentStatus(str, Enum):
	DRAFT = "DRAFT"
	UNPAID = "UNPAID"
	UNPAID_OVERDUE = "UNPAID_OVERDUE"
	PARTIAL = "PARTIAL"
	PARTIAL_OVERDUE = "PARTIAL_OVERDUE"
	PAID = "PAID"
	ADVANCE = "ADVANCE"
	NONE = "NONE"
	UNKNOWN = "UNKNOWN"


_PAYMENT_STATUS_MAP: dict[str, NormalizedPaymentStatus] = {
	"Osnutek": NormalizedPaymentStatus.DRAFT,
	"NeplacanNezapadel": NormalizedPaymentStatus.UNPAID,
	"NeplacanZapadel": NormalizedPaymentStatus.UNPAID_OVERDUE,
	"DelnoPlacanNezapadel": NormalizedPaymentStatus.PARTIAL,
	"DelnoPlacanZapadel": NormalizedPaymentStatus.PARTIAL_OVERDUE,
	"Placan": NormalizedPaymentStatus.PAID,
	"Avans": NormalizedPaymentStatus.ADVANCE,
}


def normalize_payment_status(raw: str | None) -> NormalizedPaymentStatus:
	if raw is None:
		return NormalizedPaymentStatus.NONE
	return _PAYMENT_STATUS_MAP.get(raw, NormalizedPaymentStatus.UNKNOWN)


class SefDetector(Protocol):
	"""Strategy interface for detecting whether an invoice was sent to SEF."""

	def is_sent_to_sef(self, invoice: IssuedInvoice) -> bool | None: ...


class NullSefDetector:
	"""No-op SEF detector (always returns Unknown)."""

	def is_sent_to_sef(self, invoice: IssuedInvoice) -> bool | None:
		return None


class EInvoiceAttachmentSefDetector:
	"""Detect SEF dispatch readiness/execution from Minimax IssuedInvoice fields.

	Verified in Demo SEF fixtures (`t20_1b_v2_issue.json`, `t20_1a_v2_issue.json`,
	`t20_1b_after_sef.json`, `t20_outbox_after_sef.json`):
	- Drafts (Status='O') are never sent to SEF -> False.
	- Issued invoices (Status='I') with EInvoiceAttachment != None had XML generated
	  and auto-dispatched to SEF (for Ponudnik customers) -> True.
	- Issued detail responses where EInvoiceAttachment key is explicitly null -> False.
	- List responses omit EInvoiceAttachment -> None (preserve previously stored value).
	"""

	def is_sent_to_sef(self, invoice: IssuedInvoice) -> bool | None:
		if invoice.status == "O":
			return False
		if invoice.status == "I":
			if invoice.einvoice_attachment is not None:
				return True
			if invoice.has_einvoice_field:
				return False
		return None


@dataclass(frozen=True)
class SyncDecision:
	changed: bool
	payment_status: NormalizedPaymentStatus
	raw_payment_status: str | None
	paid_value: float
	payment_delta: float
	should_create_payment_entry: bool
	sef_sent: bool | None
	reconciled: bool = True
	sync_state: str = "Synced"
	warning: str | None = None
	display_number: str | None = None


def _date_only(value: str | None) -> str | None:
	if not value:
		return None
	text = str(value).strip()
	if not text:
		return None
	return text.split("T", 1)[0].strip() or None


def evaluate_invoice_sync(
	*,
	local_row_version: str | None,
	local_paid_value: float,
	remote: IssuedInvoice,
	payment_source: str = "none",  # "none" | "minimax" | "bank_statement"
	sef_detector: SefDetector | None = None,
	local_status: str | None = None,
	local_base_grand_total: float | None = None,
	is_advance: bool = False,
	local_posting_date: str | None = None,
) -> SyncDecision:
	"""Compare remote invoice (list stub or detail) against local ERPNext state."""
	norm_status = normalize_payment_status(remote.payment_status)
	detector = sef_detector or EInvoiceAttachmentSefDetector()
	sef_sent = detector.is_sent_to_sef(remote)

	if remote.status == "O":
		if local_row_version is not None and local_row_version == remote.row_version and local_status == "O":
			return SyncDecision(
				changed=False,
				payment_status=norm_status,
				raw_payment_status=remote.payment_status,
				paid_value=0.0,
				payment_delta=0.0,
				should_create_payment_entry=False,
				sef_sent=False,
				reconciled=True,
				sync_state="Draft in Minimax",
				warning=None,
				display_number=None,
			)

		draft_total = calculate_draft_domestic_total(remote)
		if draft_total is not None and local_base_grand_total is not None:
			expected = expected_minimax_domestic_total(
				base_grand_total=local_base_grand_total,
				is_advance=is_advance,
				remote_status="O",
			)
			reconciled = reconcile_grand_total(expected, draft_total)
			if not reconciled:
				sync_state = "Amount Mismatch"
				warning = (
					f"Minimax Draft total ({draft_total} RSD) != ERPNext total ({expected} RSD). "
					"Delete draft in Minimax and Cancel+Amend in ERPNext before issuing."
				)
			else:
				sync_state = "Draft Modified in Minimax"
				warning = "Draft was modified in Minimax (totals still match ERPNext). Review before issuing."
		else:
			reconciled = True
			sync_state = "Draft Modified in Minimax"
			warning = "Draft was modified in Minimax; refresh status to verify line totals."

		return SyncDecision(
			changed=True,
			payment_status=norm_status,
			raw_payment_status=remote.payment_status,
			paid_value=0.0,
			payment_delta=0.0,
			should_create_payment_entry=False,
			sef_sent=False,
			reconciled=reconciled,
			sync_state=sync_state,
			warning=warning,
			display_number=None,
		)

	reconciled = True
	sync_state = "Synced"
	warning: str | None = None
	if remote.status == "I" and local_base_grand_total is not None:
		expected = expected_minimax_domestic_total(
			base_grand_total=local_base_grand_total,
			is_advance=is_advance,
			remote_status="I",
		)
		reconciled = reconcile_grand_total(expected, remote.invoice_value)
		if not reconciled:
			sync_state = "Amount Mismatch"
			warning = (
				f"Minimax InvoiceValue ({round2(remote.invoice_value)} RSD) != "
				f"ERPNext total ({expected} RSD). Auto-payment blocked; reconcile or issue Credit Note."
			)

	if reconciled and remote.status == "I":
		local_date = _date_only(local_posting_date)
		remote_date = _date_only(remote.date_issued)
		if local_date and remote_date and local_date != remote_date:
			warning = (
				f"Info: Minimax DateIssued ({remote_date}) differs from "
				f"ERPNext Posting Date ({local_date})."
			)

	if (
		local_row_version is not None
		and local_row_version == remote.row_version
		and (local_status is None or local_status == remote.status)
	):
		return SyncDecision(
			changed=False,
			payment_status=norm_status,
			raw_payment_status=remote.payment_status,
			paid_value=remote.paid_value,
			payment_delta=0.0,
			should_create_payment_entry=False,
			sef_sent=sef_sent,
			reconciled=reconciled,
			sync_state=sync_state,
			warning=warning,
			display_number=remote.display_number,
		)

	delta = round2(remote.paid_value - local_paid_value)
	# D5 + zero-desync guard: Only create Payment Entry when reconciled and minimax is active payment source.
	# Advance invoices (AV-, PaymentStatus='Avans') NEVER trigger automatic Payment Entries.
	create_pe = (
		reconciled
		and payment_source == "minimax"
		and delta > 0.0
		and remote.status == "I"
		and not is_advance
		and norm_status != NormalizedPaymentStatus.ADVANCE
	)
	return SyncDecision(
		changed=True,
		payment_status=norm_status,
		raw_payment_status=remote.payment_status,
		paid_value=remote.paid_value,
		payment_delta=delta,
		should_create_payment_entry=create_pe,
		sef_sent=sef_sent,
		reconciled=reconciled,
		sync_state=sync_state,
		warning=warning,
		display_number=remote.display_number,
	)
