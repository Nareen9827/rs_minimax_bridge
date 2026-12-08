frappe.ui.form.on("Minimax Outbox", {
	refresh(frm) {
		if (!frm.is_new() && !["ISSUED", "CANCELLED"].includes(frm.doc.status)) {
			frm.add_custom_button(__("Process / Retry Now"), () => {
				frm.call("retry_now").then(() => frm.reload_doc());
			});
		}
	},
});
