(() => {
const existingPurchaseInvoiceListSettings = frappe.listview_settings["Purchase Invoice"] || {};
const existingPurchaseInvoiceRefresh = existingPurchaseInvoiceListSettings.refresh;

const INBOUND_BRANCH_LABELS = {
	sef_xml: { label: "SEF XML", color: "green" },
	domestic_journal: { label: "PR Journal", color: "blue" },
	foreign_import: { label: "Foreign / Import", color: "purple" },
};

const ENRICHMENT_SOURCE_LABELS = {
	sef_xml: { label: "SEF XML", color: "green" },
	pr_journal: { label: "PR Journal", color: "blue" },
	summary: { label: "Summary", color: "orange" },
};

function render_purchase_minimax_pill(label, color) {
	const safeLabel = frappe.utils.escape_html(String(label || ""));
	const safeColor = frappe.utils.escape_html(String(color || "gray"));
	return `<span class="indicator-pill ${safeColor}">${safeLabel}</span>`;
}

const mergedPurchaseAddFields = Array.from(
	new Set([
		...(existingPurchaseInvoiceListSettings.add_fields || []),
		"minimax_received_invoice_id",
		"minimax_inbound_branch",
		"minimax_enrichment_source",
		"minimax_payment_status",
	])
);

frappe.listview_settings["Purchase Invoice"] = {
	...existingPurchaseInvoiceListSettings,
	add_fields: mergedPurchaseAddFields,
	formatters: {
		...(existingPurchaseInvoiceListSettings.formatters || {}),
		minimax_inbound_branch(val) {
			if (!val) {
				return "";
			}
			const meta = INBOUND_BRANCH_LABELS[val] || { label: val, color: "gray" };
			return render_purchase_minimax_pill(meta.label, meta.color);
		},
		minimax_enrichment_source(val) {
			if (!val) {
				return "";
			}
			const meta = ENRICHMENT_SOURCE_LABELS[val] || { label: val, color: "gray" };
			return render_purchase_minimax_pill(meta.label, meta.color);
		},
		minimax_payment_status(val) {
			if (!val) {
				return "";
			}
			const color = ["Paid", "Placan"].includes(val)
				? "green"
				: ["Partial", "DelnoPlacan"].includes(val)
					? "orange"
					: ["Overdue", "NeplacanZapadel"].includes(val)
						? "red"
						: "blue";
			return render_purchase_minimax_pill(val, color);
		},
	},
	refresh(listview) {
		if (typeof existingPurchaseInvoiceRefresh === "function") {
			existingPurchaseInvoiceRefresh.call(this, listview);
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
			if (!doc.minimax_received_invoice_id && !doc.minimax_inbound_branch) {
				continue;
			}
			const branchMeta = INBOUND_BRANCH_LABELS[doc.minimax_inbound_branch];
			const enrichMeta = ENRICHMENT_SOURCE_LABELS[doc.minimax_enrichment_source];
			const label = branchMeta ? branchMeta.label : (enrichMeta ? enrichMeta.label : "Minimax");
			const color =
				doc.minimax_enrichment_source === "summary"
					? "orange"
					: (branchMeta ? branchMeta.color : (enrichMeta ? enrichMeta.color : "blue"));
			const $badge = $('<span class="minimax-list-badge" style="margin-left: 6px; flex-shrink: 0;"></span>').html(
				render_purchase_minimax_pill(label, color)
			);
			const $target = $row.find(".list-subject").first();
			($target.length ? $target : $row.find(".level-left").first()).append($badge);
		}
	},
};
})();
