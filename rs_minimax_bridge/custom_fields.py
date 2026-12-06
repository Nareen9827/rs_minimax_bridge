from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def setup_custom_fields():
	"""Minimalni set Custom Fields (zastita MariaDB limita ~156 tekstualnih kolona na Sales Invoice)."""
	custom_fields = {
		"Sales Invoice": [
			{
				"fieldname": "custom_datum_prometa",
				"label": "Datum prometa",
				"fieldtype": "Date",
				"description": "Datum prometa za Minimax (DateTransaction). Mora biti uskladjen sa Posting Date.",
				"insert_after": "posting_date",
			},
			{
				"fieldname": "custom_minimax_section",
				"label": "Minimax RS",
				"fieldtype": "Section Break",
				"insert_after": "due_date",
			},
			{
				"fieldname": "custom_minimax_doc_number",
				"label": "Minimax Broj Racuna",
				"fieldtype": "Data",
				"read_only": 1,
				"no_copy": 1,
				"in_list_view": 1,
				"insert_after": "custom_minimax_section",
			},
			{
				"fieldname": "custom_minimax_payment_status",
				"label": "Minimax Status Placanja",
				"fieldtype": "Data",
				"read_only": 1,
				"no_copy": 1,
				"insert_after": "custom_minimax_doc_number",
			},
			{
				"fieldname": "custom_is_advance_invoice",
				"label": "Avansni racun (A)",
				"fieldtype": "Check",
				"insert_after": "custom_minimax_payment_status",
			},
		],
		"Purchase Invoice": [
			{
				"fieldname": "custom_minimax_received_id",
				"label": "Minimax Received Invoice ID",
				"fieldtype": "Data",
				"read_only": 1,
				"no_copy": 1,
				"insert_after": "bill_no",
			},
		],
		"Payment Entry": [
			{
				"fieldname": "custom_minimax_advance_id",
				"label": "Minimax Avansni Racun ID",
				"fieldtype": "Data",
				"read_only": 1,
				"no_copy": 1,
				"insert_after": "unallocated_amount",
			},
		],
		"Company": [
			{
				"fieldname": "custom_maticni_broj",
				"label": "Maticni broj (MB)",
				"fieldtype": "Data",
				"insert_after": "tax_id",
			},
		],
		"Customer": [
			{
				"fieldname": "custom_minimax_customer_id",
				"label": "Minimax Customer ID",
				"fieldtype": "Data",
				"read_only": 1,
				"no_copy": 1,
				"insert_after": "tax_id",
			},
			{
				"fieldname": "custom_maticni_broj",
				"label": "Maticni broj (MB)",
				"fieldtype": "Data",
				"description": "8-cifreni maticni broj u APR-u",
				"insert_after": "custom_minimax_customer_id",
			},
			{
				"fieldname": "custom_jbkjs",
				"label": "JBKJS (B2G)",
				"fieldtype": "Data",
				"description": "5-cifreni broj budzetskog korisnika",
				"insert_after": "custom_maticni_broj",
			},
			{
				"fieldname": "custom_subject_to_vat",
				"label": "PDV Status (SubjectToVAT)",
				"fieldtype": "Select",
				"options": "D\nM\nN",
				"default": "D",
				"description": "D = obveznik PDV, M = mali obveznik bez PDV, N = fizicko lice",
				"insert_after": "custom_jbkjs",
			},
			{
				"fieldname": "custom_einvoice_issuing",
				"label": "EInvoiceIssuing (SEF)",
				"fieldtype": "Select",
				"options": "\nPonudnik\nSeNePripravlja\nEPosta\nSEF",
				"insert_after": "custom_subject_to_vat",
			},
		],
		"Supplier": [
			{
				"fieldname": "custom_minimax_supplier_id",
				"label": "Minimax Supplier ID",
				"fieldtype": "Data",
				"read_only": 1,
				"no_copy": 1,
				"insert_after": "tax_id",
			},
			{
				"fieldname": "custom_maticni_broj",
				"label": "Maticni broj (MB)",
				"fieldtype": "Data",
				"insert_after": "custom_minimax_supplier_id",
			},
			{
				"fieldname": "custom_subject_to_vat",
				"label": "PDV Status (SubjectToVAT)",
				"fieldtype": "Select",
				"options": "D\nM\nN",
				"default": "D",
				"insert_after": "custom_maticni_broj",
			},
			{
				"fieldname": "custom_einvoice_issuing",
				"label": "EInvoiceIssuing",
				"fieldtype": "Select",
				"options": "\nPonudnik\nSeNePripravlja\nEPosta\nSEF",
				"insert_after": "custom_subject_to_vat",
			},
		],
		"Item": [
			{
				"fieldname": "custom_minimax_item_id",
				"label": "Minimax Item ID",
				"fieldtype": "Data",
				"read_only": 1,
				"no_copy": 1,
				"insert_after": "item_code",
			},
		],
		"Address": [
			{
				"fieldname": "custom_gln",
				"label": "GLN (e-Otpremnica)",
				"fieldtype": "Data",
				"insert_after": "country",
			},
		],
		"Warehouse": [
			{
				"fieldname": "custom_gln",
				"label": "GLN (e-Otpremnica)",
				"fieldtype": "Data",
				"insert_after": "warehouse_type",
			},
		],
	}
	create_custom_fields(custom_fields, update=True)
