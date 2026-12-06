frappe.ui.form.on("Purchase Invoice", {
	refresh(frm) {
		if (frm.is_new() || frm.doc.docstatus !== 1) return;

		if (frm.doc.custom_minimax_received_id) {
			frm.dashboard.set_headline_alert(
				`<b>Minimax Received Invoice ID:</b> ${frappe.utils.escape_html(frm.doc.custom_minimax_received_id)}`,
				"green"
			);
			return;
		}

		frm.add_custom_button(__("Posalji kao Nacrt u Minimax RS"), () => {
			frappe.call({
				method: "rs_minimax_bridge.api.inbound.enqueue_manual_purchase_push",
				args: { pinv_name: frm.doc.name },
				freeze: true,
				callback() {
					frappe.show_alert({
						message: __("Purchase Invoice je dodat u Minimax Sync Queue (Draft)."),
						indicator: "blue",
					});
					frm.reload_doc();
				},
			});
		}, __("Minimax RS"));
	},
});
