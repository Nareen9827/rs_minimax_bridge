frappe.ui.form.on("Sales Invoice", {
	refresh(frm) {
		if (frm.is_new()) return;

		frappe.call({
			method: "rs_minimax_bridge.api.outbox.get_invoice_sync_summary",
			args: { sinv_name: frm.doc.name },
			callback(r) {
				const q = r.message;
				frm.dashboard.clear_headline();

				if (q) {
					let color = "blue";
					if (q.status === "Failed") color = "red";
					else if (q.minimax_doc_status === "Izdat") color = "green";
					else if (q.status === "Pending" || q.status === "Processing") color = "orange";

					const parts = [
						`<b>Minimax Queue:</b> ${frappe.utils.escape_html(q.status || "-")}`,
						`<b>ID:</b> ${frappe.utils.escape_html(q.minimax_id || "-")}`,
						`<b>Broj:</b> ${frappe.utils.escape_html(q.minimax_doc_number || frm.doc.custom_minimax_doc_number || "-")}`,
						`<b>Status:</b> ${frappe.utils.escape_html(q.minimax_doc_status || "-")}`,
					];
					if (q.gov_status) {
						parts.push(`<b>SEF:</b> ${frappe.utils.escape_html(q.gov_status)}`);
					}
					if (frm.doc.custom_minimax_payment_status) {
						parts.push(`<b>Placanje:</b> ${frappe.utils.escape_html(frm.doc.custom_minimax_payment_status)}`);
					}
					if (q.error_message) {
						parts.push(`<br><span class="text-danger">${frappe.utils.escape_html(q.error_message.slice(0, 260))}</span>`);
					}
					frm.dashboard.set_headline_alert(parts.join(" | "), color);
				}

				if (frm.doc.docstatus === 1) {
					const canPush =
						!q ||
						q.status === "Failed" ||
						!q.minimax_id ||
						(q.minimax_doc_status || "").includes("Nacrt");

					if (canPush) {
						frm.add_custom_button(__("Posalji / Azuriraj u Minimax RS"), () => {
							frappe.call({
								method: "rs_minimax_bridge.api.outbox.enqueue_manual_push",
								args: { sinv_name: frm.doc.name },
								freeze: true,
								callback(res) {
									frappe.show_alert({
										message: __("Dodato u Minimax Sync Queue ({0})", [res.message?.action || "Push"]),
										indicator: "blue",
									});
									frm.reload_doc();
								},
							});
						}, __("Minimax RS"));
					}

					if (q && q.minimax_id) {
						frm.add_custom_button(__("Osvezi status i SEF iz Minimax"), () => {
							frappe.call({
								method: "rs_minimax_bridge.api.pull.sync_single_invoice_status",
								args: { sinv_name: frm.doc.name },
								freeze: true,
								callback(res) {
									const d = res.message || {};
									frappe.show_alert({
										message: __("Broj: {0} | Status: {1} | SEF: {2}", [d.doc_number || "-", d.doc_status || "-", d.sef_status || "-"]),
										indicator: d.discrepancy ? "red" : "green",
									});
									frm.reload_doc();
								},
							});
						}, __("Minimax RS"));
					}
				}

				if (q && q.name) {
					frm.add_custom_button(__("Otvori Sync Queue zapis"), () => {
						frappe.set_route("Form", "Minimax Sync Queue", q.name);
					}, __("Minimax RS"));
				}
			},
		});
	},
});
