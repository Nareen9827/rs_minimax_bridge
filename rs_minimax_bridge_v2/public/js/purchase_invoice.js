(() => {
const BRANCH_BADGES = {
	sef_xml: { label: "Branch: SEF UBL XML", color: "green" },
	domestic_journal: { label: "Branch: Domestic (PR Journal)", color: "blue" },
	foreign_import: { label: "Branch: Foreign / Import", color: "purple" },
};

const ENRICHMENT_BADGES = {
	sef_xml: { label: "Enriched: SEF XML", color: "green" },
	pr_journal: { label: "Enriched: PR Journal", color: "blue" },
	summary: { label: "Enriched: Summary Only", color: "orange" },
};

function get_payment_status_color(status) {
	const text = String(status || "").trim();
	if (["Paid", "Placan"].includes(text)) {
		return "green";
	}
	if (["Partial", "DelnoPlacan"].includes(text)) {
		return "orange";
	}
	if (["Overdue", "NeplacanZapadel"].includes(text)) {
		return "red";
	}
	return "blue";
}

function is_safe_pdf_attachment(att) {
	if (!att || typeof att.file_url !== "string") {
		return false;
	}
	const url = att.file_url.trim();
	if (!url.startsWith("/files/") && !url.startsWith("/private/files/")) {
		return false;
	}
	const name = String(att.file_name || "").trim();
	return /\.pdf$/i.test(url.split("?")[0]) || /\.pdf$/i.test(name);
}

function render_minimax_pdf_preview(frm) {
	const $container = (frm.dashboard && frm.dashboard.wrapper) || (frm.layout && frm.layout.wrapper);
	if (!$container || !$container.length) {
		return;
	}
	$container.find(".minimax-pdf-preview-wrap").remove();

	const attachments =
		frm.attachments && typeof frm.attachments.get_attachments === "function"
			? frm.attachments.get_attachments()
			: [];
	const pdfs = (attachments || []).filter(is_safe_pdf_attachment);
	if (!pdfs.length) {
		return;
	}

	const $wrap = $('<div class="minimax-pdf-preview-wrap"></div>').css({
		"margin-top": "10px",
		"margin-bottom": "10px",
	});
	const $details = $('<details class="minimax-pdf-preview"></details>').css({
		border: "1px solid var(--border-color)",
		"border-radius": "6px",
		padding: "8px 12px",
		background: "var(--card-bg, #fff)",
	});
	const $summary = $("<summary></summary>")
		.css({
			cursor: "pointer",
			"font-weight": "600",
			"user-select": "none",
		})
		.text(__("Minimax PDF Preview ({0} attached)", [pdfs.length]));
	$details.append($summary);

	const $body = $('<div class="minimax-pdf-preview-body"></div>').css("margin-top", "10px");
	const $toolbar = $("<div></div>").css({
		display: "flex",
		"align-items": "center",
		gap: "8px",
		"margin-bottom": "8px",
		"flex-wrap": "wrap",
	});

	let activeUrl = pdfs[0].file_url.trim();

	if (pdfs.length > 1) {
		const $select = $('<select class="form-control input-xs"></select>').css({
			width: "auto",
			"max-width": "380px",
		});
		for (const pdf of pdfs) {
			const url = pdf.file_url.trim();
			const label = pdf.file_name || url.split("/").pop() || "document.pdf";
			$("<option>").val(url).text(label).appendTo($select);
		}
		$select.val(activeUrl);
		$select.on("change", () => {
			activeUrl = $select.val();
			$openLink.attr("href", activeUrl);
			if ($details.prop("open")) {
				$iframe.attr("src", activeUrl);
			}
		});
		$toolbar.append($select);
	}

	const $openLink = $('<a target="_blank" rel="noopener noreferrer" class="btn btn-xs btn-default"></a>')
		.attr("href", activeUrl)
		.text(__("Open PDF in New Tab"));
	$toolbar.append($openLink);
	$body.append($toolbar);

	const $iframe = $("<iframe></iframe>").attr("loading", "lazy").css({
		width: "100%",
		height: "650px",
		border: "1px solid var(--border-color)",
		"border-radius": "4px",
		background: "#f8f9fa",
	});
	$body.append($iframe);
	$details.append($body);

	$details.on("toggle", () => {
		if ($details.prop("open") && $iframe.attr("src") !== activeUrl) {
			$iframe.attr("src", activeUrl);
		}
	});

	$wrap.append($details);
	$container.append($wrap);
}

frappe.ui.form.on("Purchase Invoice", {
	refresh(frm) {
		if (frm.is_new() || !frm.doc.minimax_received_invoice_id) {
			return;
		}

		const branch = frm.doc.minimax_inbound_branch;
		if (branch && BRANCH_BADGES[branch]) {
			const badge = BRANCH_BADGES[branch];
			frm.dashboard.add_indicator(__(badge.label), badge.color);
		}

		const enrichment = frm.doc.minimax_enrichment_source;
		if (enrichment && ENRICHMENT_BADGES[enrichment]) {
			const badge = ENRICHMENT_BADGES[enrichment];
			frm.dashboard.add_indicator(__(badge.label), badge.color);
		}

		if (frm.doc.minimax_payment_status) {
			frm.dashboard.add_indicator(
				__("Minimax Payment: {0}", [frm.doc.minimax_payment_status]),
				get_payment_status_color(frm.doc.minimax_payment_status)
			);
		}

		if (frm.doc.docstatus === 0 && enrichment === "summary") {
			frm.dashboard.set_headline_alert(
				__(
					"Imported as Summary Draft (no XML/PR journal rows yet). Review accounts or click "
					+ "'Refresh from Minimax' after booking in Minimax PR journal."
				),
				"orange"
			);
		}

		render_minimax_pdf_preview(frm);

		frm.add_custom_button(
			__("Refresh from Minimax"),
			() => {
				frappe.call({
					method: "rs_minimax_bridge_v2.services.inbound.refresh_received_invoice_from_minimax",
					args: { purchase_invoice_name: frm.doc.name },
					freeze: true,
					freeze_message: __("Refreshing received invoice from Minimax..."),
				}).then((r) => {
					if (r.message) {
						frm.reload_doc();
						const msg = r.message.re_enriched
							? __("Re-enriched Draft from Minimax PR journal ({0}).", [
								r.message.minimax_payment_status || "-",
							])
							: __("Minimax payment status: {0} (Paid: {1}).", [
								r.message.minimax_payment_status || "-",
								r.message.minimax_paid_value || 0,
							]);
						frappe.show_alert({
							message: msg,
							indicator: r.message.re_enriched ? "green" : "blue",
						});
					}
				});
			},
			__("Minimax")
		);
	},
});
})();
