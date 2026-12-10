(() => {
const REFERENCE_SELECTOR_SPECS = [
	{
		fieldname: "currency_id",
		catalogKey: "currencies",
		optional: false,
		getId: (row) => row.currency_id,
		getLabel: (row) => `${row.code || ""} — ${row.name || ""} (#${row.currency_id})`.trim(),
	},
	{
		fieldname: "default_payment_method_id",
		catalogKey: "payment_methods",
		optional: true,
		getId: (row) => row.payment_method_id,
		getLabel: (row) => {
			const typePart = row.type_code ? ` [${row.type_code}]` : "";
			const defaultPart = row.is_default ? " ★" : "";
			const inactivePart = row.usage === "N" ? " [Inactive]" : "";
			return `${row.name || ""}${typePart}${defaultPart}${inactivePart} (#${row.payment_method_id})`;
		},
		sortRows: (rows) =>
			[...rows].sort((a, b) => {
				const aInactive = a.usage === "N" ? 1 : 0;
				const bInactive = b.usage === "N" ? 1 : 0;
				if (aInactive !== bInactive) {
					return aInactive - bInactive;
				}
				return (b.is_default ? 1 : 0) - (a.is_default ? 1 : 0);
			}),
	},
	{
		fieldname: "default_warehouse_id",
		catalogKey: "warehouses",
		optional: true,
		getId: (row) => row.warehouse_id,
		getLabel: (row) => {
			const codePart = row.code ? `${row.code} — ` : "";
			return `${codePart}${row.name || ""} (#${row.warehouse_id})`;
		},
	},
	{
		fieldname: "issued_invoice_template_id",
		catalogKey: "report_templates",
		optional: false,
		getId: (row) => row.report_template_id,
		getLabel: (row) => {
			const dt = row.display_type ? ` [${row.display_type}]` : "";
			const def = row.is_default ? " ★" : "";
			return `${row.name || ""}${dt}${def} (#${row.report_template_id})`;
		},
		isRecommended: (row) => (row.display_type || "").toUpperCase() === "IR",
	},
	{
		fieldname: "proforma_template_id",
		catalogKey: "report_templates",
		optional: true,
		getId: (row) => row.report_template_id,
		getLabel: (row) => {
			const dt = row.display_type ? ` [${row.display_type}]` : "";
			const def = row.is_default ? " ★" : "";
			return `${row.name || ""}${dt}${def} (#${row.report_template_id})`;
		},
		isRecommended: (row) => (row.display_type || "").toUpperCase() === "PR",
	},
	{
		fieldname: "advance_template_id",
		catalogKey: "report_templates",
		optional: true,
		getId: (row) => row.report_template_id,
		getLabel: (row) => {
			const dt = row.display_type ? ` [${row.display_type}]` : "";
			const def = row.is_default ? " ★" : "";
			return `${row.name || ""}${dt}${def} (#${row.report_template_id})`;
		},
		isRecommended: (row) => {
			const dt = (row.display_type || "").toUpperCase();
			return dt === "AV" || (dt === "IR" && /avan/i.test(row.name || ""));
		},
	},
	{
		fieldname: "delivery_note_template_id",
		catalogKey: "report_templates",
		optional: true,
		getId: (row) => row.report_template_id,
		getLabel: (row) => {
			const dt = row.display_type ? ` [${row.display_type}]` : "";
			const def = row.is_default ? " ★" : "";
			return `${row.name || ""}${dt}${def} (#${row.report_template_id})`;
		},
		isRecommended: (row) => (row.display_type || "").toUpperCase() === "DO",
	},
	{
		fieldname: "default_numbering_id",
		catalogKey: "document_numberings",
		optional: true,
		getId: (row) => row.document_numbering_id,
		getLabel: (row) => {
			const dt = row.document_type ? ` [${row.document_type}]` : "";
			const code = row.code ? `${row.code} — ` : "";
			return `${code}${row.name || ""}${dt} (#${row.document_numbering_id})`;
		},
		isRecommended: (row) =>
			(row.document_type || "").toUpperCase() === "R"
			&& !/^AV/i.test(row.code || "")
			&& !/avan/i.test(row.name || ""),
	},
	{
		fieldname: "proforma_numbering_id",
		catalogKey: "document_numberings",
		optional: true,
		getId: (row) => row.document_numbering_id,
		getLabel: (row) => {
			const dt = row.document_type ? ` [${row.document_type}]` : "";
			const code = row.code ? `${row.code} — ` : "";
			return `${code}${row.name || ""}${dt} (#${row.document_numbering_id})`;
		},
		isRecommended: (row) =>
			(row.document_type || "").toUpperCase() === "P"
			|| /^PF/i.test(row.code || "")
			|| /predra/i.test(row.name || ""),
	},
	{
		fieldname: "advance_numbering_id",
		catalogKey: "document_numberings",
		optional: true,
		getId: (row) => row.document_numbering_id,
		getLabel: (row) => {
			const dt = row.document_type ? ` [${row.document_type}]` : "";
			const code = row.code ? `${row.code} — ` : "";
			return `${code}${row.name || ""}${dt} (#${row.document_numbering_id})`;
		},
		isRecommended: (row) =>
			/^AV/i.test(row.code || "") || /avan/i.test(row.name || ""),
	},
];

function parse_reference_catalog(rawJson) {
	if (!rawJson || typeof rawJson !== "string") {
		return {};
	}
	try {
		const parsed = JSON.parse(rawJson);
		return parsed && typeof parsed === "object" ? parsed : {};
	} catch (_err) {
		return {};
	}
}

function append_catalog_options($parent, rows, spec) {
	const seen = new Set();
	for (const row of rows) {
		const rawId = spec.getId(row);
		if (rawId === undefined || rawId === null || rawId === "") {
			continue;
		}
		const idStr = String(rawId);
		if (seen.has(idStr)) {
			continue;
		}
		seen.add(idStr);
		$("<option>").val(idStr).text(spec.getLabel(row)).appendTo($parent);
	}
	return seen;
}

function render_single_reference_selector(frm, spec, catalog) {
	const field = frm.fields_dict[spec.fieldname];
	if (!field || !field.$wrapper) {
		return;
	}
	field.$wrapper.find(".minimax-ref-selector-wrap").remove();

	const rawRows = Array.isArray(catalog[spec.catalogKey]) ? catalog[spec.catalogKey] : [];
	if (!rawRows.length) {
		return;
	}

	const rows = spec.sortRows ? spec.sortRows(rawRows) : rawRows;
	const $anchor = field.$wrapper.find(".control-input-wrapper").first();
	if (!$anchor.length) {
		return;
	}

	const $wrap = $('<div class="minimax-ref-selector-wrap"></div>').css("margin-top", "4px");
	const $select = $('<select class="form-control input-xs minimax-ref-selector"></select>');

	const blankLabel = spec.optional
		? __("— None (0) / Select from catalog —")
		: __("— Select from catalog —");
	$("<option>").val("").text(blankLabel).appendTo($select);

	const seenIds = new Set();
	if (spec.isRecommended) {
		const recommended = [];
		const other = [];
		for (const row of rows) {
			if (spec.isRecommended(row)) {
				recommended.push(row);
			} else {
				other.push(row);
			}
		}
		if (recommended.length && other.length) {
			const $recGroup = $("<optgroup>").attr("label", __("Recommended"));
			for (const id of append_catalog_options($recGroup, recommended, spec)) {
				seenIds.add(id);
			}
			$recGroup.appendTo($select);

			const $otherGroup = $("<optgroup>").attr("label", __("Other"));
			for (const id of append_catalog_options($otherGroup, other, spec)) {
				seenIds.add(id);
			}
			$otherGroup.appendTo($select);
		} else {
			for (const id of append_catalog_options($select, recommended.length ? recommended : other, spec)) {
				seenIds.add(id);
			}
		}
	} else {
		for (const id of append_catalog_options($select, rows, spec)) {
			seenIds.add(id);
		}
	}

	const rawVal = frm.doc[spec.fieldname];
	const currentVal = rawVal ? parseInt(rawVal, 10) : 0;
	const currentStr = currentVal > 0 ? String(currentVal) : "";
	if (currentStr && !seenIds.has(currentStr)) {
		$("<option>")
			.val(currentStr)
			.text(__("Custom / Unlisted (#{0})", [currentStr]))
			.appendTo($select);
	}
	$select.val(currentStr);

	const isReadOnly =
		!frm.has_perm("write")
		|| (typeof frm.is_read_only === "function" && frm.is_read_only())
		|| Boolean(field.df && field.df.read_only);
	$select.prop("disabled", isReadOnly);

	$select.on("change", () => {
		const selected = $select.val();
		if (!selected) {
			if (spec.optional) {
				frm.set_value(spec.fieldname, 0);
			}
			return;
		}
		const parsed = parseInt(selected, 10);
		if (!Number.isNaN(parsed)) {
			frm.set_value(spec.fieldname, parsed);
		}
	});

	$wrap.append($select);
	$anchor.after($wrap);
}

function render_reference_selectors(frm) {
	const catalog = parse_reference_catalog(frm.doc.reference_catalog_json);
	for (const spec of REFERENCE_SELECTOR_SPECS) {
		render_single_reference_selector(frm, spec, catalog);
	}
}

const SETTINGS_HANDLERS = {
	refresh(frm) {
		render_reference_selectors(frm);
		if (frm.is_new()) {
			return;
		}
		frm.add_custom_button(__("Test Connection"), () => {
			frm.call("test_connection").then((r) => {
				if (r.message) {
					frm.reload_doc();
					frappe.msgprint({
						title: __("Minimax Connection OK"),
						indicator: "green",
						message: __("Connected to organisation {0} ({1}). Quota 24h: {2}/{3}", [
							r.message.organisation_id,
							r.message.organisation_name || "-",
							r.message.quota_last_24h,
							r.message.daily_quota,
						]),
					});
				}
			});
		}, __("Minimax Actions"));

		frm.add_custom_button(__("Fetch Catalogs & Defaults"), () => {
			frm.call("sync_reference_data").then((r) => {
				if (r.message) {
					frm.reload_doc();
					frappe.show_alert({
						message: __("Minimax reference catalogs updated ({0} VAT rates, {1} templates).", [
							r.message.vat_rates_count,
							r.message.templates_count,
						]),
						indicator: "green",
					});
				}
			});
		}, __("Minimax Actions"));

		frm.add_custom_button(__("Sync Payment Statuses"), () => {
			frm.call("sync_statuses_now").then((r) => {
				if (r.message) {
					frappe.show_alert({
						message: __("Checked {0} issued invoices, updated {1}.", [
							r.message.checked,
							r.message.updated,
						]),
						indicator: "blue",
					});
				}
			});
		}, __("Minimax Actions"));

		frm.add_custom_button(__("Import Received Invoices"), () => {
			frm.call("import_received_now").then((r) => {
				if (r.message) {
					frappe.show_alert({
						message: __("Created {0} Draft Purchase Invoices, updated {1}.", [
							r.message.created,
							r.message.updated,
						]),
						indicator: "green",
					});
				}
			});
		}, __("Minimax Actions"));

		frm.add_custom_button(__("Sync Items from Minimax"), () => {
			frm.call("sync_items_now").then((r) => {
				if (r.message) {
					frappe.show_alert({
						message: __("Minimax Items synced: {0} created, {1} updated, {2} skipped.", [
							r.message.created,
							r.message.updated,
							r.message.skipped,
						]),
						indicator: "green",
					});
				}
			});
		}, __("Minimax Actions"));

		frm.add_custom_button(__("Sync Customers from Minimax"), () => {
			frm.call("sync_customers_now").then((r) => {
				if (r.message) {
					frappe.show_alert({
						message: __(
							"Minimax Customers synced: {0} created, {1} updated, {2} skipped, {3} suppliers enriched, {4} party links.",
							[
								r.message.created,
								r.message.updated,
								r.message.skipped,
								r.message.suppliers_enriched || 0,
								r.message.party_links_created || 0,
							]
						),
						indicator: "green",
					});
				}
			});
		}, __("Minimax Actions"));
	},
	reference_catalog_json(frm) {
		render_reference_selectors(frm);
	},
};

for (const spec of REFERENCE_SELECTOR_SPECS) {
	SETTINGS_HANDLERS[spec.fieldname] = (frm) => {
		const catalog = parse_reference_catalog(frm.doc.reference_catalog_json);
		render_single_reference_selector(frm, spec, catalog);
	};
}

frappe.ui.form.on("Minimax Settings", SETTINGS_HANDLERS);
})();
