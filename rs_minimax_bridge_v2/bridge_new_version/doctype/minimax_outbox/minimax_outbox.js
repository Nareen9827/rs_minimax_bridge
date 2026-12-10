frappe.ui.form.on("Minimax Outbox", {
	refresh(frm) {
		if (frm.is_new()) {
			return;
		}
		if (frm.doc.status === "DRAFT_AWAITING_ISSUE") {
			frm.add_custom_button(__("Issue Draft in Minimax"), () => {
				frappe.confirm(
					__(
						"Issuing this invoice in Minimax will assign an official number and "
						+ "automatically send an e-Racun to SEF if the customer is configured as Ponudnik. Continue?"
					),
					() => frm.call("issue_draft_now").then(() => frm.reload_doc())
				);
			});
		} else if (!["ISSUED", "CANCELLED"].includes(frm.doc.status)) {
			frm.add_custom_button(__("Process / Retry Now"), () => {
				frm.call("retry_now").then(() => frm.reload_doc());
			});
		}
	},
});
