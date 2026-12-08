frappe.ui.form.on("Sales Invoice", {
	refresh(frm) {
		if (frm.doc.docstatus !== 1 || frm.doc.minimax_skip_sync) {
			return;
		}
		if (frm.doc.minimax_id) {
			frm.add_custom_button(__("Attach Minimax PDF"), () => {
				frappe.call({
					method: "rs_minimax_bridge_v2.services.outbound.attach_minimax_pdf",
					args: { sales_invoice_name: frm.doc.name },
					freeze: true,
					freeze_message: __("Downloading PDF from Minimax..."),
				}).then((r) => {
					if (r.message) {
						frm.reload_doc();
						frappe.show_alert({
							message: __("Attached {0}", [r.message.file_name]),
							indicator: "green",
						});
					}
				});
			}, __("Minimax"));
		} else {
			frm.add_custom_button(__("Enqueue Minimax Sync"), () => {
				frappe.call({
					method: "rs_minimax_bridge_v2.services.outbound.enqueue_sales_invoice_manual",
					args: { sales_invoice_name: frm.doc.name },
				}).then((r) => {
					if (r.message) {
						frappe.show_alert({
							message: __("Queued in Minimax Outbox: {0}", [r.message.outbox_name]),
							indicator: "blue",
						});
					}
				});
			}, __("Minimax"));
		}
	},
});
