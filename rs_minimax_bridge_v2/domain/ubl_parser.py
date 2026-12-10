"""Pure Python parser for Serbian SEF UBL 2.1 XML documents (Invoice / CreditNote)."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from .invoice_math import round2

_NS = {
	"cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
	"cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2",
}
_INVOICE_TAG = "{urn:oasis:names:specification:ubl:schema:xsd:Invoice-2}Invoice"
_CREDIT_NOTE_TAG = "{urn:oasis:names:specification:ubl:schema:xsd:CreditNote-2}CreditNote"

_UBL_UOM_MAP: dict[str, str] = {
	"H87": "Nos",
	"C62": "Nos",
	"EA": "Nos",
	"PCE": "Nos",
	"KGM": "Kg",
	"GRM": "Gram",
	"MTR": "Meter",
	"LTR": "Litre",
	"HUR": "Hour",
	"DAY": "Day",
	"MTK": "Square Meter",
	"MTQ": "Cubic Meter",
	"SET": "Set",
	"BOX": "Box",
	"TNE": "Tonne",
}


@dataclass(frozen=True)
class UblInvoiceLine:
	name: str
	description: str | None
	seller_item_id: str | None
	quantity: float
	unit_code: str | None
	line_extension_amount: float
	unit_price_net: float
	vat_percent: float
	vat_category: str | None
	exemption_reason_code: str | None


@dataclass(frozen=True)
class UblTaxSubtotal:
	taxable_amount: float
	tax_amount: float
	vat_percent: float
	vat_category: str | None
	exemption_reason_code: str | None


@dataclass(frozen=True)
class UblParsedInvoice:
	document_type: str
	invoice_type_code: str | None
	currency_code: str | None
	lines: list[UblInvoiceLine]
	tax_subtotals: list[UblTaxSubtotal]
	line_extension_amount: float
	tax_exclusive_amount: float
	tax_inclusive_amount: float
	allowance_total_amount: float
	charge_total_amount: float
	prepaid_amount: float
	payable_rounding_amount: float
	payable_amount: float


def map_ubl_unit_code_to_uom(unit_code: str | None) -> str | None:
	code = (unit_code or "").strip().upper()
	if not code:
		return None
	return _UBL_UOM_MAP.get(code)


def _collapse_ws(value: str | None) -> str:
	if not value:
		return ""
	return re.sub(r"\s+", " ", value).strip()


def _float(value: str | None, default: float = 0.0) -> float:
	if value is None:
		return default
	text = value.strip()
	if not text:
		return default
	try:
		return float(text)
	except ValueError:
		return default


def _find_document_element(root: ET.Element) -> tuple[ET.Element, str] | None:
	if root.tag == _INVOICE_TAG:
		return root, "Invoice"
	if root.tag == _CREDIT_NOTE_TAG:
		return root, "CreditNote"
	inv = root.find(f".//{_INVOICE_TAG}")
	if inv is not None:
		return inv, "Invoice"
	cn = root.find(f".//{_CREDIT_NOTE_TAG}")
	if cn is not None:
		return cn, "CreditNote"
	return None


def parse_sef_ubl_xml(raw_xml: str | bytes) -> UblParsedInvoice | None:
	"""Parse a Serbian SEF UBL 2.1 Invoice or CreditNote XML (standalone or inside DocumentEnvelope)."""
	if not raw_xml:
		return None
	try:
		if isinstance(raw_xml, bytes):
			text = raw_xml.decode("utf-8", errors="replace").lstrip("\ufeff \t\r\n")
		else:
			text = raw_xml.lstrip("\ufeff \t\r\n")
		if not text:
			return None
		root = ET.fromstring(text)
	except ET.ParseError:
		return None

	found = _find_document_element(root)
	if found is None:
		return None
	doc_el, doc_type = found

	type_code_tag = "cbc:InvoiceTypeCode" if doc_type == "Invoice" else "cbc:CreditNoteTypeCode"
	invoice_type_code = _collapse_ws(doc_el.findtext(type_code_tag, namespaces=_NS)) or None
	currency_code = _collapse_ws(doc_el.findtext("cbc:DocumentCurrencyCode", namespaces=_NS)) or None

	lmt = doc_el.find("cac:LegalMonetaryTotal", _NS)
	line_ext_total = _float(lmt.findtext("cbc:LineExtensionAmount", namespaces=_NS)) if lmt is not None else 0.0
	tax_excl_total = _float(lmt.findtext("cbc:TaxExclusiveAmount", namespaces=_NS)) if lmt is not None else 0.0
	tax_incl_total = _float(lmt.findtext("cbc:TaxInclusiveAmount", namespaces=_NS)) if lmt is not None else 0.0
	allowance_total = (
		_float(lmt.findtext("cbc:AllowanceTotalAmount", namespaces=_NS)) if lmt is not None else 0.0
	)
	charge_total = _float(lmt.findtext("cbc:ChargeTotalAmount", namespaces=_NS)) if lmt is not None else 0.0
	prepaid_total = _float(lmt.findtext("cbc:PrepaidAmount", namespaces=_NS)) if lmt is not None else 0.0
	rounding_total = (
		_float(lmt.findtext("cbc:PayableRoundingAmount", namespaces=_NS)) if lmt is not None else 0.0
	)
	payable_total = _float(lmt.findtext("cbc:PayableAmount", namespaces=_NS)) if lmt is not None else 0.0

	grouped_taxes: dict[tuple[float, str | None, str | None], tuple[float, float]] = {}
	for tt in doc_el.findall("cac:TaxTotal", _NS):
		for st in tt.findall("cac:TaxSubtotal", _NS):
			taxable = _float(st.findtext("cbc:TaxableAmount", namespaces=_NS))
			tax_amt = _float(st.findtext("cbc:TaxAmount", namespaces=_NS))
			vat_pct = round2(_float(st.findtext("cac:TaxCategory/cbc:Percent", namespaces=_NS)))
			vat_cat = _collapse_ws(st.findtext("cac:TaxCategory/cbc:ID", namespaces=_NS)) or None
			reason = (
				_collapse_ws(st.findtext("cac:TaxCategory/cbc:TaxExemptionReasonCode", namespaces=_NS)) or None
			)
			key = (vat_pct, vat_cat, reason)
			prev_base, prev_tax = grouped_taxes.get(key, (0.0, 0.0))
			grouped_taxes[key] = (round2(prev_base + taxable), round2(prev_tax + tax_amt))

	tax_subtotals = [
		UblTaxSubtotal(
			taxable_amount=base,
			tax_amount=tax,
			vat_percent=pct,
			vat_category=cat,
			exemption_reason_code=reason,
		)
		for (pct, cat, reason), (base, tax) in grouped_taxes.items()
	]

	line_nodes = doc_el.findall("cac:InvoiceLine", _NS)
	qty_tag = "cbc:InvoicedQuantity"
	if not line_nodes:
		line_nodes = doc_el.findall("cac:CreditNoteLine", _NS)
		qty_tag = "cbc:CreditedQuantity"

	parsed_lines: list[UblInvoiceLine] = []
	for ln in line_nodes:
		qty_el = ln.find(qty_tag, _NS)
		raw_qty = _float(qty_el.text if qty_el is not None else None, default=1.0)
		qty = raw_qty if raw_qty > 0 else 1.0
		unit_code = _collapse_ws(qty_el.attrib.get("unitCode") if qty_el is not None else None) or None
		line_ext = _float(ln.findtext("cbc:LineExtensionAmount", namespaces=_NS))
		unit_price_net = round(line_ext / qty, 6) if qty != 0 else line_ext

		raw_name = _collapse_ws(ln.findtext("cac:Item/cbc:Name", namespaces=_NS))
		raw_desc = _collapse_ws(ln.findtext("cac:Item/cbc:Description", namespaces=_NS))
		name = raw_name or raw_desc or "Stavka"
		description = raw_desc if (raw_desc and raw_desc != name) else None
		seller_id = (
			_collapse_ws(ln.findtext("cac:Item/cac:SellersItemIdentification/cbc:ID", namespaces=_NS)) or None
		)
		vat_pct = round2(
			_float(ln.findtext("cac:Item/cac:ClassifiedTaxCategory/cbc:Percent", namespaces=_NS))
		)
		vat_cat = (
			_collapse_ws(ln.findtext("cac:Item/cac:ClassifiedTaxCategory/cbc:ID", namespaces=_NS)) or None
		)
		reason = (
			_collapse_ws(
				ln.findtext("cac:Item/cac:ClassifiedTaxCategory/cbc:TaxExemptionReasonCode", namespaces=_NS)
			)
			or None
		)
		parsed_lines.append(
			UblInvoiceLine(
				name=name,
				description=description,
				seller_item_id=seller_id,
				quantity=qty,
				unit_code=unit_code,
				line_extension_amount=round2(line_ext),
				unit_price_net=unit_price_net,
				vat_percent=vat_pct,
				vat_category=vat_cat,
				exemption_reason_code=reason,
			)
		)

	return UblParsedInvoice(
		document_type=doc_type,
		invoice_type_code=invoice_type_code,
		currency_code=currency_code,
		lines=parsed_lines,
		tax_subtotals=tax_subtotals,
		line_extension_amount=round2(line_ext_total),
		tax_exclusive_amount=round2(tax_excl_total),
		tax_inclusive_amount=round2(tax_incl_total),
		allowance_total_amount=round2(allowance_total),
		charge_total_amount=round2(charge_total),
		prepaid_amount=round2(prepaid_total),
		payable_rounding_amount=round2(rounding_total),
		payable_amount=round2(payable_total),
	)
