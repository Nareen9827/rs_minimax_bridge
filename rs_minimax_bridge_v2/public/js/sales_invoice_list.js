(() => {
const existingSalesInvoiceListSettings = frappe.listview_settings["Sales Invoice"] || {};
const existingSalesInvoiceOnload = existingSalesInvoiceListSettings.onload;
const existingSalesInvoiceRefresh = existingSalesInvoiceListSettings.refresh;

const SYNC_STATE_COLORS = {
	Synced: "green",
	"Draft in Minimax": "blue",
	"Draft Modified in Minimax": "orange",
	"Retry Scheduled": "orange",
	"Amount Mismatch": "red",
	"Draft Deleted in Minimax": "red",
	"Cancelled in ERPNext (Issued in Minimax)": "red",
	"Sync Failed": "red",
};

function render_minimax_pill(label, color) {
	const safeLabel = frappe.utils.escape_html(String(label || ""));
	const safeColor = frappe.utils.escape_html(String(color || "gray"));
	return `<span class="indicator-pill ${safeColor}">${safeLabel}</span>`;
}

function is_eligible_minimax_draft(doc) {
	return (
		doc
		&& Number(doc.docstatus) === 1
		&& Boolean(doc.minimax_id)
		&& String(doc.minimax_status || "").trim().toUpperCase() === "O"
		&& doc.minimax_sync_state !== "Amount Mismatch"
	);
}

function format_bulk_issue_summary(res) {
	const issued = Array.isArray(res.issued) ? res.issued : [];
	const skipped = Array.isArray(res.skipped) ? res.skipped : [];
	const failed = Array.isArray(res.failed) ? res.failed : [];

	const lines = [
		`<p><strong>${__("Issued")}:</strong> ${issued.length} &nbsp;|&nbsp; `
		+ `<strong>${__("Skipped")}:</strong> ${skipped.length} &nbsp;|&nbsp; `
		+ `<strong>${__("Failed")}:</strong> ${failed.length}</p>`,
	];

	if (issued.length) {
		const items = issued
			.map(
				(row) =>
					`<li>${frappe.utils.escape_html(row.name)} → ${frappe.utils.escape_html(
						row.minimax_display_number || String(row.minimax_invoice_id || "")
					)}</li>`
			)
			.join("");
		lines.push(`<p><strong>${__("Issued in Minimax")}:</strong></p><ul>${items}</ul>`);
	}
	if (failed.length) {
		const items = failed
			.map(
				(row) =>
					`<li>${frappe.utils.escape_html(row.name)}: ${frappe.utils.escape_html(
						row.error || "Unknown error"
					)}</li>`
			)
			.join("");
		lines.push(`<p><strong>${__("Errors")}:</strong></p><ul>${items}</ul>`);
	}
	if (skipped.length) {
		const items = skipped
			.map(
				(row) =>
					`<li>${frappe.utils.escape_html(row.name)}: ${frappe.utils.escape_html(
						row.reason || "Skipped"
					)}</li>`
			)
			.join("");
		lines.push(`<p><strong>${__("Skipped")}:</strong></p><ul>${items}</ul>`);
	}

	return lines.join("");
}

const mergedSalesAddFields = Array.from(
	new Set([
		...(existingSalesInvoiceListSettings.add_fields || []),
		"minimax_id",
		"minimax_number",
		"minimax_status",
		"minimax_sync_state",
		"minimax_sef_sent",
	])
);

frappe.listview_settings["Sales Invoice"] = {
	...existingSalesInvoiceListSettings,
	add_fields: mergedSalesAddFields,
	formatters: {
		...(existingSalesInvoiceListSettings.formatters || {}),
		minimax_sync_state(val) {
			if (!val) {
				return "";
			}
			return render_minimax_pill(val, SYNC_STATE_COLORS[val] || "gray");
		},
		minimax_status(val) {
			if (!val) {
				return "";
			}
			const color = val === "I" ? "green" : val === "O" ? "blue" : "red";
			return render_minimax_pill(val, color);
		},
	},
	onload(listview) {
		if (typeof existingSalesInvoiceOnload === "function") {
			existingSalesInvoiceOnload.call(this, listview);
		}
		listview.page.add_action_item(__("Issue Draft in Minimax"), () => {
			const checked = listview.get_checked_items() || [];
			if (!checked.length) {
				frappe.msgprint(__("Select at least one Sales Invoice first."));
				return;
			}
			const eligible = checked.filter(is_eligible_minimax_draft);
			if (!eligible.length) {
				frappe.msgprint(
					__(
						"None of the selected rows are eligible Minimax Drafts "
						+ "(requires Submitted invoice with Minimax Status = O and no Amount Mismatch)."
					)
				);
				return;
			}
			const skippedCount = checked.length - eligible.length;
			const skippedNote = skippedCount
				? " " + __("{0} selected invoice(s) will be skipped because they are not eligible Drafts.", [skippedCount])
				: "";

			frappe.confirm(
				__(
					"Issue {0} Minimax Draft(s)? Issuing assigns official numbers, automatically dispatches "
					+ "e-Racun to SEF for Ponudnik customers, and cannot be cancelled directly afterwards.{1}",
					[eligible.length, skippedNote]
				),
				() => {
					frappe.call({
						method: "rs_minimax_bridge_v2.services.outbound.bulk_issue_minimax_drafts",
						args: {
							sales_invoice_names: JSON.stringify(eligible.map((d) => d.name)),
						},
						freeze: true,
						freeze_message: __("Issuing Minimax Drafts..."),
					}).then((r) => {
						if (r.message) {
							const hasIssues =
								(r.message.failed && r.message.failed.length)
								|| (r.message.skipped && r.message.skipped.length);
							if (hasIssues) {
								frappe.msgprint({
									title: __("Bulk Issue Result"),
									indicator: r.message.failed && r.message.failed.length ? "orange" : "blue",
									message: format_bulk_issue_summary(r.message),
								});
							} else {
								frappe.show_alert({
									message: __("Issued {0} invoice(s) in Minimax.", [
										(r.message.issued || []).length,
									]),
									indicator: "green",
								});
							}
							listview.refresh();
						}
					});
				}
			);
		});
	},
	refresh(listview) {
		if (typeof existingSalesInvoiceRefresh === "function") {
			existingSalesInvoiceRefresh.call(this, listview);
		}
		if (!listview || !listview.$result || !Array.isArray(listview.data)) {
			return;
		}
		const rowMap = new Map();
		listview.$result.find(".list-row-container").each((_idx, el) => {
			const $container = $(el);
			const rowName =
				$container.find(".list-row-checkbox").attr("data-name")
				|| $container.find("a[data-name]").attr("data-name")
				|| (el.dataset && el.dataset.name);
			if (rowName) {
				rowMap.set(rowName, $container);
			}
		});
		for (const doc of listview.data) {
			const $row = rowMap.get(doc.name);
			if (!$row) {
				continue;
			}
			$row.find(".minimax-list-badge").remove();
			const state = doc.minimax_sync_state || (doc.minimax_status ? `MM:${doc.minimax_status}` : "");
			if (!state) {
				continue;
			}
			const color =
				SYNC_STATE_COLORS[doc.minimax_sync_state]
				|| (doc.minimax_status === "I" ? "green" : doc.minimax_status === "O" ? "blue" : "gray");
			const text = doc.minimax_number ? `${state} (${doc.minimax_number})` : state;
			const $badge = $('<span class="minimax-list-badge" style="margin-left: 6px; flex-shrink: 0;"></span>').html(
				render_minimax_pill(text, color)
			);
			const $target = $row.find(".list-subject").first();
			($target.length ? $target : $row.find(".level-left").first()).append($badge);
		}
	},
};
})();
