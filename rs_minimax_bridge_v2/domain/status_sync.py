"""Pure status-sync logic for Minimax -> ERPNext (D5 payment source abstraction)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from ..minimax.schemas import IssuedInvoice
from .invoice_math import round2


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
	"""Default detector until G3 (exact SEF-sent API indicator) is verified."""

	def is_sent_to_sef(self, invoice: IssuedInvoice) -> bool | None:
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


def evaluate_invoice_sync(
	*,
	local_row_version: str | None,
	local_paid_value: float,
	remote: IssuedInvoice,
	payment_source: str = "none",  # "none" | "minimax" | "bank_statement"
	sef_detector: SefDetector | None = None,
) -> SyncDecision:
	"""Compare remote list item against local state (0 extra API calls when unchanged)."""
	norm_status = normalize_payment_status(remote.payment_status)
	detector = sef_detector or NullSefDetector()
	sef_sent = detector.is_sent_to_sef(remote)

	if local_row_version is not None and local_row_version == remote.row_version:
		return SyncDecision(
			changed=False,
			payment_status=norm_status,
			raw_payment_status=remote.payment_status,
			paid_value=remote.paid_value,
			payment_delta=0.0,
			should_create_payment_entry=False,
			sef_sent=sef_sent,
		)

	delta = round2(remote.paid_value - local_paid_value)
	# D5: Only one active payment source per invoice may create Payment Entry.
	create_pe = payment_source == "minimax" and delta > 0.0 and remote.status == "I"
	return SyncDecision(
		changed=True,
		payment_status=norm_status,
		raw_payment_status=remote.payment_status,
		paid_value=remote.paid_value,
		payment_delta=delta,
		should_create_payment_entry=create_pe,
		sef_sent=sef_sent,
	)
